"""实时督导的决策依据校验；验证来源与新鲜度，不替模型评判路线价值。"""
from __future__ import annotations

import copy
import hashlib
import json
import sqlite3
import time
from typing import Any

from spiritscout.core.models import BlackboardLayer


def research_context(records: dict[str, dict]) -> dict:
    """仅改变传输布局；按任务/路线共享身份字段，保留全部正文、来源、时间及额外字段。"""
    if not records:
        return records
    from spiritscout.gateway.context import estimate_input_tokens

    defaults = {'kind': 'research_update', 'source': 'executor_public_statement', 'assessment': 'unverified'}
    tasks: dict[str, dict] = {}
    for identifier, row in records.items():
        if row.get('id') != identifier or not isinstance(row.get('task_id'), str) or not isinstance(row.get('route_id'), str):
            return records
        # defaults 只代表原来就存在且值相同的字段，不能为旧记录补造元数据。
        if any(key not in row for key in defaults):
            return records
        entry = {key: value for key, value in row.items()
                 if key not in {'id', 'task_id', 'route_id'} and (key not in defaults or value != defaults[key])}
        tasks.setdefault(row['task_id'], {}).setdefault(row['route_id'], {})[identifier] = entry
    grouped = {'format': 'research_by_route_v1', 'defaults': defaults, 'tasks': tasks,
               'notice': '按 tasks[任务ID][路线ID][记录ID] 读取，省略字段沿用 defaults；布局变化不撤销发现。'}
    def wire(value):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    original, candidate = wire(records), wire(grouped)
    if (len(candidate.encode()) < len(original.encode()) and estimate_input_tokens([
            {'role': 'user', 'content': candidate}]) <= estimate_input_tokens([{'role': 'user', 'content': original}])):
        return grouped
    return records


def feedback_revisions(digest: dict) -> dict[str, str]:
    """只比较已产生内容的执行者回执；普通进度增长不会作废老师正在生成的提示。"""
    return {task['task_id']: SupervisionGate._digest([
        [instruction.get('id'), route, feedback]
        for instruction in task.get('steering', [])
        for route, feedback in (instruction.get('feedback') or {}).items()
        if feedback.get('status') != 'delivered' and feedback.get('detail')])
        for task in digest['tasks']}


class InvestigationFeedback:
    """合并实际执行变化；不依赖展示元数据，也不把结果签名当解题收益。"""

    def __init__(self, interval: float = 30.0) -> None:
        self.base_interval = interval
        self.interval = interval
        self.reviewed_at = time.monotonic()
        self.records: dict[tuple[str, Any], dict] = {}
        self.outcomes: dict[str, dict[str, str]] = {}
        self.pending: dict[str, list[dict]] = {}
        self.cursor = (0.0, '')
        self.steps: dict[str, int] = {}
        self.information: dict[str, set[str]] = {}
        self.last_novel: dict[str, float] = {}
        self.last_work: dict[str, float] = {}
        self.last_new_action: dict[str, float] = {}
        self.diagnosed: dict[str, str] = {}
        self.observed_problems: dict[str, str] = {}
        self.last_actions: dict[str, str] = {}

    @staticmethod
    def _information_signature(row: dict, result: Any) -> str:
        parsed = result.parsed if result is not None else {}
        if row.get('tool_name') == 'http_probe' and parsed.get('body_sha256'):
            # 请求 URL、存储路径、日期变化不等于出现新的响应内容。
            material = [parsed.get('status_code'), parsed['body_sha256'],
                        {key: value for key, value in (parsed.get('headers') or {}).items()
                         if key.lower() not in {'date', 'x-request-id', 'x-correlation-id', 'traceparent'}},
                        parsed.get('http_failure')]
        else:
            material = [result.stdout, result.stderr, result.error] if result is not None else None
        return SupervisionGate._digest([row.get('tool_name'), material])

    def poll(self, digest: dict, journal: Any, *, now: float | None = None) -> bool:
        clock = time.monotonic() if now is None else now
        tasks = {str(task['task_id']): task for task in [*digest['tasks'], *digest.get('completed_tasks', [])]}
        self.pending = {tid: rows for tid, rows in self.pending.items() if tid in tasks}
        self.outcomes = {tid: rows for tid, rows in self.outcomes.items() if tid in tasks}
        self.steps = {tid: value for tid, value in self.steps.items() if tid in tasks}
        for records in (self.information, self.last_novel, self.last_work, self.last_new_action,
                        self.diagnosed, self.observed_problems, self.last_actions):
            for tid in list(records):
                if tid not in tasks:
                    records.pop(tid)
        for tid, task in tasks.items():
            steps = sum(route.get('steps_executed', 0) for route in task.get('_supervision', []))
            if steps > self.steps.get(tid, 0):
                self.steps[tid] = steps
                self.last_work[tid] = clock
                self.last_novel.setdefault(tid, clock)
                self.pending.setdefault(tid, []).append({'source': 'task_state', 'completed_steps': steps})
        cached = {}
        reader = getattr(journal, 'completed_after', None)
        rows = reader(self.cursor, list(tasks)) if callable(reader) else (
            list(reversed(journal.list_recent(500))) if callable(getattr(journal, 'list_recent', None)) else [])
        if rows and callable(reader):
            self.cursor = (rows[-1]['updated_at'], rows[-1]['invocation_id'])
        for row in rows:
            tid = row.get('task_id')
            if tid not in tasks or row.get('execution_status') not in {
                    'succeeded', 'failed', 'cancelled', 'unknown', 'denied'}:
                continue
            key = (row['invocation_id'], row.get('updated_at'))
            if key in self.records:
                cached[key] = self.records[key]
                continue
            result = journal.result(row['invocation_id'])
            signature = SupervisionGate._result_signature(row, result)
            action = SupervisionGate._digest([row.get('tool_name'), row.get('params_digest'), row.get('identity_id')])
            self.last_actions[tid] = action
            previous = self.outcomes.setdefault(tid, {})
            new_action = action not in previous
            if new_action or row.get('tool_name') in {'shell_wait', 'task_wait', 'shell_output', 'task_output'}:
                self.last_new_action[tid] = clock
            item = {name: row.get(name) for name in ('invocation_id', 'tool_name', 'execution_status')}
            item.update(result_signature=signature, same_request_result=previous.get(action) == signature)
            previous[action] = signature
            self.last_work[tid] = clock
            self.last_novel.setdefault(tid, clock)
            information = self.information.setdefault(tid, set())
            shape = self._information_signature(row, result)
            successful = row['execution_status'] == 'succeeded' and result is not None and result.ok
            novel = successful and not result.reuse and shape not in information
            item['new_result_shape'] = novel
            if novel:
                self.last_novel[tid] = clock
            information.add(shape)
            if len(information) > 500:
                information.pop()
            # 只保留近期签名目录；完整实验记录仍在执行台账。
            if len(previous) > 500:
                previous.pop(next(iter(previous)))
            if result is not None:
                item.update(execution_ok=result.ok, reuse=bool(result.reuse),
                            result_preview=(result.stdout or result.stderr or result.error or '')[:600],
                            parameters_preview=json.dumps(journal.parameters(row['invocation_id']) or {},
                                                          ensure_ascii=False)[:400])
            cached[key] = item
            self.pending.setdefault(tid, []).append(item)
        self.records = cached
        attention = False
        self.observed_problems = {}
        for tid, task in tasks.items():
            rows = self.pending.get(tid, [])
            if rows:
                stalled_for = clock - self.last_novel.get(tid, self.reviewed_at)
                reasons = []
                # 不用输出形态替代研究进展：不同实验即使返回相同结果也继续自主执行。
                if task in digest['tasks'] and clock - self.last_work.get(tid, clock) < self.base_interval:
                    if not self.outcomes.get(tid) and stalled_for >= self.interval:
                        reasons.append('stalled_exploration')
                    elif clock - self.last_new_action.get(tid, clock) >= self.interval:
                        # 时间戳等原始输出变化不能无限掩盖同一操作的重复；只请求诊断，不判失败。
                        reasons.append('repeated_operation')
                latest = next((row for row in reversed(rows) if row.get('invocation_id')), {})
                if reasons:
                    problem = SupervisionGate._digest([reasons, self.last_actions.get(tid), latest.get('execution_status')])
                    self.observed_problems[tid] = problem
                    if self.diagnosed.get(tid) == problem:
                        reasons = []
                attention |= bool(reasons)
                task['execution_feedback'] = {
                    'source': 'runtime_records', 'completed_calls': sum('invocation_id' in row for row in rows),
                    'completed_steps': self.steps.get(tid, 0),
                    'same_request_results': sum(row.get('same_request_result', False) for row in rows),
                    'reused_calls': sum(row.get('reuse', False) for row in rows),
                    'recent_results': rows[-6:],
                    'assistance_reasons': reasons,
                    'seconds_without_new_result': round(max(0, stalled_for), 1),
                    'note': '执行状态与结果签名是观测，不表示取得答案、阶段完成或假设已证实。'}
        return attention and clock - self.reviewed_at >= self.interval

    def consumed(self) -> None:
        """只有已纳入主控请求的变化才出队；模型等待期间的执行仍可继续汇入。"""
        self.pending.clear()
        self.diagnosed.update(self.observed_problems)
        self.reviewed_at = time.monotonic()

    def settled(self, *, changed: bool) -> None:
        """主控选择继续等待时合并更多回执；有实际调整后恢复及时反馈。"""
        self.interval = self.base_interval if changed else min(self.interval * 2, self.base_interval * 4)


def execution_digest(journal: Any, task_id: str, cache: dict | None = None) -> list[dict[str, Any]]:
    """本任务最近实际执行的紧凑证据；成功执行不等同于漏洞或假设验证成功。"""
    if journal is None or not callable(getattr(journal, "list_recent", None)):
        return []
    reader = getattr(journal, 'recent_for_task', None)
    records = reader(task_id, 8) if callable(reader) else [
        row for row in journal.list_recent(500) if row.get('task_id') == task_id][:8]
    revision = [(row['invocation_id'], row.get('updated_at')) for row in records]
    if (cache is not None and task_id in cache and cache[task_id]['owner'] is journal
            and cache[task_id]['revision'] == revision):
        return copy.deepcopy(cache[task_id]['rows'])
    out = []
    for row in reversed(records):
        result = journal.result(row["invocation_id"])
        item = {k: row.get(k) for k in ("invocation_id", "tool_name", "params_digest", "execution_status")}
        if result is not None:
            content = (result.stdout or "") + "\n" + (result.stderr or "") + "\n" + (result.error or "")
            item.update(exit_code=result.returncode, execution_ok=result.ok,
                        result_digest=hashlib.sha256(content.encode()).hexdigest(),
                        stdout_preview=(result.stdout or "")[:500], stderr_preview=(result.stderr or "")[:500],
                        error=result.error, workdir=result.parsed.get("workdir"),
                        output_file=result.parsed.get("output_file"), partial=True)
            parameters = journal.parameters(row["invocation_id"]) or {}
            item["parameters_preview"] = json.dumps(parameters, ensure_ascii=False)[:500]
        out.append(item)
    if cache is not None:
        cache[task_id] = {'owner': journal, 'revision': revision, 'rows': copy.deepcopy(out)}
    return out


def record_ref(ref: dict[str, Any]) -> str:
    return f'{ref["layer"]}:{ref["record_id"]}@{ref["version"]}'


def platform_ref(progress: dict[str, Any]) -> str:
    value = {key: val for key, val in progress.items() if key != 'updated_at'}
    return 'platform:' + hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def check_basis(bb: Any, item: dict[str, Any], task_ids: list[str],
                *, current_platform: str = '') -> bool:
    refs = item.get('basis_refs')
    if not isinstance(refs, list) or not refs or len(refs) > 6 or bb is None:
        return False
    snapshot, evidence = False, False
    for ref in refs:
        if not isinstance(ref, str):
            return False
        if ref.startswith('platform:'):
            if ref != current_platform:
                return False
            evidence = True
            continue
        layer, _, identifier = ref.partition(':')
        key, _, version = identifier.rpartition('@')
        try:
            if not key or not version.isdigit():
                return False
            row = bb.read_versioned(BlackboardLayer(layer), key)
        except (ValueError, TypeError, sqlite3.Error):
            return False
        if row is None or row[1] != int(version):
            return False
        data = row[0]
        if layer == 'task_state':
            task = data.get('task') or {}
            cid = str(((task.get('payload') or {}).get('challenge') or {}).get('id') or '')
            if key not in task_ids or cid != str(item.get('id') or '') or task.get('status') not in {'running', 'dispatched', 'pending'}:
                return False
            snapshot = True
        else:
            owner = (data.get('provenance') or {}).get('producer', {}).get('task_id') or data.get('task_id')
            if owner not in task_ids or data.get('evidence_state') not in {'observed', 'supported', 'independently_verified'}:
                return False
            evidence = True
    # 暂缓派工允许引用现场摘要；取消／释放须有同题事实或当前平台状态，不凭摘要单独执行。
    critical = item.get('cancel_running') is True or item.get('release_instance') is True
    return snapshot and (not critical or evidence)


class SupervisionGate:
    """按实际结果与显式阻塞触发督导；待执行指令期间保留尚未消费的变化。"""

    def __init__(self) -> None:
        self.seen: dict[str, dict[str, str]] = {}
        self.results: dict[tuple[str, Any], str] = {}
        self.platform = ""
        self.completed = ""

    @staticmethod
    def _digest(value: Any) -> str:
        return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                          default=str).encode()).hexdigest()

    @classmethod
    def _result_signature(cls, row: dict[str, Any], result: Any) -> str:
        parsed = result.parsed if result is not None else {}
        if row.get("tool_name") == "http_probe" and (parsed.get("body_sha256") or parsed.get("http_failure")):
            # 保存路径、调用 ID 和响应 Date 不是新的目标证据；传输失败也不等于业务拒绝。
            content = {key: parsed.get(key) for key in (
                "status_code", "body_sha256", "final_url", "redirect_chain", "content_type",
                "response_source", "http_failure", "download_complete", "body_truncated", "redirects")}
            content["headers"] = {key: value for key, value in (parsed.get("headers") or {}).items()
                                  if key.lower() not in {"date", "x-request-id", "x-correlation-id", "traceparent"}}
        else:
            content = ((result.stdout, result.stderr, result.error) if result is not None else None)
        return cls._digest([row.get("execution_status"), content])

    def ready(self, digest: dict[str, Any], journal: Any, ring: Any, *, milestones_only: bool = False,
              guidance_only: bool = False) -> bool:
        tasks = {str(task["task_id"]): task for task in digest["tasks"] if task.get("task_id")}
        self.seen = {key: value for key, value in self.seen.items() if key in tasks}
        signals: dict[str, dict[str, str]] = {key: {} for key in tasks}
        records = (journal.list_recent(500) if not milestones_only and journal is not None
                   and callable(getattr(journal, "list_recent", None)) else [])
        cached = {}
        # 同一动作重试只比较最新一次结果；不因滚动窗口淘汰旧调用而触发。
        for row in sorted(records, key=lambda row: row.get("updated_at") or row.get("created_at") or 0):
            tid = row.get("task_id")
            if tid not in tasks or row.get("execution_status") not in {"succeeded", "failed", "cancelled", "unknown", "denied"}:
                continue
            key = (row["invocation_id"], row.get("updated_at"))
            signature = self.results.get(key)
            if signature is None:
                signature = self._result_signature(row, journal.result(row["invocation_id"]))
            cached[key] = signature
            signals[tid][self._digest([row.get("tool_name"), row.get("params_digest"), row.get("identity_id")])] = signature
        self.results = cached
        for tid, task in tasks.items():
            # 轻量部署已提供实际执行摘要，沿用它的结果契约。
            for row in ([] if milestones_only else task.get("executions", [])):
                if row.get("execution_status") not in {"succeeded", "failed", "cancelled", "unknown", "denied"}:
                    continue
                signals[tid][self._digest([row.get("tool_name"), row.get("params_digest"), row.get("identity_id")])] = self._digest(
                    [row.get("execution_status"), row.get("exit_code"), row.get("result_digest")])
            for route in task.get("_supervision", task.get("routes", [])):
                payload = {key: route.get(key) for key in ("findings", "blockers")}
                if guidance_only:
                    payload.pop('findings', None)
                payload["blocked"] = route.get("status") in {"failed", "blocked"}
                key = "route:" + str(route.get("route_id") or route.get("route") or "")
                if any(payload.values()) or key in self.seen.get(tid, {}):
                    signals[tid][key] = self._digest(payload)
            for instruction in task.get("steering", []):
                for route, feedback in (instruction.get("feedback") or {}).items():
                    if feedback.get('status') != 'delivered' and feedback.get('detail'):
                        signals[tid]['feedback:' + str(instruction.get('id')) + route] = self._digest(feedback)
                    if feedback.get("status") == "blocked":
                        signals[tid]["blocked:" + str(instruction.get("id")) + route] = self._digest(feedback)
            if task.get('discoveries'):
                discoveries = [row for row in task['discoveries'] if not guidance_only or row.get('state') == 'blocked']
                if discoveries or 'discoveries' in self.seen.get(tid, {}):
                    signals[tid]['discoveries'] = self._digest(discoveries)
        ready = False
        available = False
        for tid, task in tasks.items():
            seen = self.seen.setdefault(tid, {})
            if ring is not None and ring.pending_steering(task.get("agent"), task_id=tid) is not None:
                # 纠正可能写在 accepted 中；未收口指令不能把它连同普通结果一起屏蔽。
                feedback = {key: value for key, value in signals[tid].items() if key.startswith('feedback:')}
                ready |= any(seen.get(key) != value for key, value in feedback.items())
                seen.update(feedback)
                continue
            available = True
            ready |= any(seen.get(key) != value for key, value in signals[tid].items())
            seen.update(signals[tid])
        platform = digest.get("platform_progress") or {}
        if available and platform:
            fingerprint = self._digest(platform)
            ready |= fingerprint != self.platform
            self.platform = fingerprint
        completed = digest.get('completed_tasks') or []
        if available and completed:
            fingerprint = self._digest(completed)
            ready |= fingerprint != self.completed
            self.completed = fingerprint
        return ready
