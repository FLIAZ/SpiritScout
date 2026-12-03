"""子 Agent 协同台账：共享尝试记录、进展和督导意见。

尝试记录用于提示同伴已有结果；是否复查、换向或结束由模型决定。"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import time
from typing import Any

from spiritscout.core.attempts import AttemptLedger, exact_key
from spiritscout.core.audit import AuditLogger, NullAuditLogger
from spiritscout.core.ids import new_id
from spiritscout.core.models import AgentType, BlackboardLayer

# 判定「无产出」的价值阈值：低于此值的已完成尝试对同伴构成避让信号
ZERO_OUTCOME = 0.1


def attempt_key(method: str, url: str, params: dict[str, Any] | None = None) -> str:
    """完整方法、目标与参数的摘要键；仅表达精确相同，不推断意图。"""
    return exact_key(method.upper(), url, params)



class RingLedger:
    """会话内环形共享台账：已尝试登记 + 督导建议（全部子 Agent 与灵枢共持一份）。"""

    def __init__(self, audit: AuditLogger | None = None):
        self._audit = audit or NullAuditLogger()
        self._attempts: dict[str, dict] = {}
        self.exact = AttemptLedger()
        self._steering: dict[str, dict] = {}       # agent_key → 最新督导建议
        self._task_steering: dict[str, dict] = {}
        self._steer_sequence = 0
        self._instructions: dict[str, dict] = {}
        self._blackboard: Any = None
        self._instruction_waiters: dict[asyncio.Event, tuple[str, str]] = {}
        self._discoveries: dict[str, dict[str, dict]] = {}
        self._stage_handoffs: dict[str, dict] = {}
        self._guidance_requests: dict[str, dict] = {}
        self._guidance_waiters: dict[str, asyncio.Event] = {}
        self._hints: dict[str, list[dict]] = {}
        self._research_updates: dict[str, dict] = {}

    def bind_blackboard(self, blackboard: Any) -> None:
        self._blackboard = blackboard
        rows = blackboard.query(BlackboardLayer.TOPOLOGY, limit=10000, data_filter=("kind", "instruction"))
        for row in sorted(rows, key=lambda item: item["data"].get("ts", 0)):
            record = {key: value for key, value in row["data"].items() if key != "kind"}
            self._instructions.setdefault(record["id"], record)
            if not record.get("superseded"):
                if record.get("task_id"):
                    self._task_steering[record["task_id"]] = record
                else:
                    self._steering[record["agent"]] = record
        for record in self._instructions.values():
            self._persist_instruction(record)
        for row in blackboard.query(BlackboardLayer.TOPOLOGY, limit=-1, data_filter=('kind', 'research_update')):
            record = row['data']
            self._research_updates[record['id']] = record

    def record_research_update(self, task_id: str, route_id: str, detail: dict) -> None:
        """自动传递已有公开说明，不分析语义、不提升为事实，也不触发额外模型调用。"""
        text = detail.get('text')
        if not isinstance(text, str) or not text.strip():
            return
        material = json.dumps([task_id, route_id, detail.get('turn'), text], ensure_ascii=False)
        identifier = 'research-' + hashlib.sha256(material.encode()).hexdigest()[:24]
        if identifier in self._research_updates:
            return
        record = {'id': identifier, 'kind': 'research_update', 'task_id': task_id, 'route_id': route_id,
                  'turn': detail.get('turn'), 'text': text, 'source': 'executor_public_statement',
                  'assessment': 'unverified', 'ts': time.time()}
        self._research_updates[identifier] = record
        if self._blackboard is not None:
            self._blackboard.write(BlackboardLayer.TOPOLOGY, identifier, record, updated_by='ring')

    def research_updates_for(self, task_ids: list[str]) -> dict[str, dict]:
        owners = set(task_ids)
        return {key: copy.deepcopy(row) for key, row in list(self._research_updates.items())
                if row['task_id'] in owners}

    def _persist_instruction(self, record: dict) -> None:
        if self._blackboard is not None:
            data = {"kind": "instruction", **record}
            if self._blackboard.read(BlackboardLayer.TOPOLOGY, record["id"]) != data:
                self._blackboard.write(BlackboardLayer.TOPOLOGY, record["id"], data,
                                       agent_type=AgentType.MASTER, updated_by="ring")

    # ------------------------------------------------------------ 已尝试登记

    def lookup_attempt(self, key: str) -> dict | None:
        return self._attempts.get(key)

    def should_avoid(self, key: str, *, agent_id: str) -> dict | None:
        """兼容的低价值历史查询；结果只供参考，执行入口不据此跳过整个步骤。"""
        rec = self._attempts.get(key)
        if rec is None or rec["agent_id"] == agent_id:
            return None
        return rec if rec["outcome"] < ZERO_OUTCOME else None

    def record_attempt(self, key: str, *, agent_id: str, agent_name: str,
                       action: str, outcome: float, note: str) -> None:
        """登记一次已执行尝试（后写不覆盖高价值先写：保留更有信息量的记录）。"""
        old = self._attempts.get(key)
        if old is not None and old["outcome"] >= outcome:
            return
        self._attempts[key] = {
            "agent_id": agent_id, "agent_name": agent_name, "action": action,
            "outcome": round(outcome, 3), "note": note[:200],
            "ts": time.time(),
        }

    # ------------------------------------------------------------ 督导通道

    def steer(self, agent_key: str, hint: str, *, rationale: str = "",
              task_id: str = "", supersedes: list[str] | None = None,
              source_id: str = "") -> str:
        """新指令排队保留；只有明确替代同一收件人的旧指令才使其失效。"""
        if source_id:
            existing = next((record for record in self._instructions.values()
                             if record.get("source_id") == source_id), None)
            if existing is not None:
                return existing["id"]
        for identifier in supersedes or []:
            old = self._instructions.get(identifier)
            if old and old["agent"] == agent_key and old["task_id"] == task_id:
                old["superseded"] = True
                self._persist_instruction(old)
        record = {"id": new_id("steer"), "agent": agent_key,
                  "task_id": task_id, "hint": hint, "rationale": rationale,
                  "feedback": {}, "ts": time.time(), "source_id": source_id}
        self._instructions[record["id"]] = record
        if task_id:
            self._task_steering[task_id] = record
        else:
            self._steering[agent_key] = record
        self._persist_instruction(record)
        self._audit.log("ring.steer", "ring", dict(record))
        for event, (agent, task) in list(self._instruction_waiters.items()):
            if agent == agent_key and (not task_id or task == task_id):
                event.set()
        return record["id"]

    async def wait_for_steering(self, agent_key: str, *, task_id: str,
                                seen_ids: set[str]) -> None:
        """等待本任务的新指令；先登记再检查，避免模型返回与等待注册间丢唤醒。"""
        event = asyncio.Event()
        self._instruction_waiters[event] = (agent_key, task_id)
        try:
            if task_id in self._stage_handoffs or any(row['id'] not in seen_ids for row in
                    [*self.steerings_for(agent_key, task_id=task_id), *self.hints_for(task_id)]):
                return
            await event.wait()
        finally:
            self._instruction_waiters.pop(event, None)

    def request_stage_handoff(self, task_id: str, handoff: dict) -> None:
        """主控要求在工具边界交接，不能中断或重放已发出的动作。"""
        self._stage_handoffs[task_id] = dict(handoff)
        self._audit.log('task.handoff_requested', 'master', {'task_id': task_id, **handoff})
        for event, (_, task) in list(self._instruction_waiters.items()):
            if task == task_id:
                event.set()
        for request in self.guidance_requests_for(task_id):
            self.finish_guidance(request['id'], error='主控要求阶段交接，当前求助已结束；保留研究现场。')

    def stage_handoff_for(self, task_id: str) -> dict | None:
        record = self._stage_handoffs.get(task_id)
        return dict(record) if record is not None else None

    def request_guidance(self, task_id: str, route_id: str, question: str, tried: str,
                         evidence_refs: list[str], *, agent_key: str = '') -> str:
        identifier = new_id('guidance')
        record = {'id': identifier, 'task_id': task_id, 'route_id': route_id, 'question': question,
                  'tried': tried, 'evidence_refs': list(evidence_refs), 'status': 'pending', 'agent': agent_key}
        self._guidance_requests[identifier] = record
        self._audit.log('agent.guidance_requested', agent_key or 'ring', dict(record))
        return identifier

    def guidance_requests_for(self, task_id: str) -> list[dict]:
        return [dict(record) for record in list(self._guidance_requests.values())
                if record['task_id'] == task_id and record['status'] == 'pending']

    def finish_guidance(self, identifier: str, *, hint: str = '', error: str = '') -> bool:
        record = self._guidance_requests.get(identifier)
        if record is None or record['status'] != 'pending':
            return False
        record.update(status='failed' if error else 'answered', hint=hint, error=error)
        self._audit.log('master.guidance_answered', 'master', dict(record))
        event = self._guidance_waiters.get(identifier)
        if event is not None:
            event.set()
        return True

    async def wait_guidance(self, identifier: str) -> dict:
        event = asyncio.Event()
        self._guidance_waiters[identifier] = event
        try:
            if self._guidance_requests[identifier]['status'] == 'pending':
                await event.wait()
            return dict(self._guidance_requests[identifier])
        except asyncio.CancelledError:
            self.finish_guidance(identifier, error='执行者已停止等待，求助取消；不重放任何动作。')
            raise
        finally:
            self._guidance_waiters.pop(identifier, None)
            self._guidance_requests.pop(identifier, None)

    def advise(self, task_id: str, hint: str, rationale: str = '') -> None:
        record = {'id': new_id('hint'), 'task_id': task_id, 'hint': hint, 'rationale': rationale}
        self._hints.setdefault(task_id, []).append(record)
        del self._hints[task_id][:-16]
        self._audit.log('master.hint', 'master', dict(record))
        for event, (_, task) in list(self._instruction_waiters.items()):
            if task == task_id:
                event.set()

    def hints_for(self, task_id: str) -> list[dict]:
        return [dict(record) for record in self._hints.get(task_id, [])]

    def record_discovery(self, task_id: str, discovery: dict) -> None:
        """发现是执行者自报的协同信号，不提升为已验证事实。"""
        records = self._discoveries.setdefault(task_id, {})
        records[str(discovery['key'])] = dict(discovery)
        while len(records) > 16:
            records.pop(next(iter(records)))

    def discoveries_for(self, task_id: str) -> list[dict]:
        return [dict(row) for row in self._discoveries.get(task_id, {}).values()]

    def steerings_for(self, agent_key: str, *, task_id: str = "") -> list[dict]:
        """公共指令与本任务的未撤回指令同时可见，各路线独立反馈。"""
        return [{**record, "feedback": {key: dict(value) for key, value in record["feedback"].copy().items()
                                       if not task_id or value["task_id"] == task_id}}
                for record in list(self._instructions.values())
                if record["agent"] == agent_key and not record.get("superseded")
                and (not record["task_id"] or record["task_id"] == task_id)]

    def steering_for(self, agent_key: str, *, task_id: str = "") -> dict | None:
        records = self.steerings_for(agent_key, task_id=task_id)
        return records[-1] if records else None

    def pending_steering(self, agent_key: str, *, task_id: str) -> dict | None:
        """返回该任务最新的未收口指令；无反馈也视为尚待投递/执行。"""
        latest = self.steering_for(agent_key, task_id=task_id)
        if latest is None:
            return None
        feedback = list((latest.get("feedback") or {}).values())
        if feedback and all(item.get("status") in {"completed", "blocked"}
                            for item in feedback):
            return None
        return latest

    def active_steering(self, agent_key: str, *, task_id: str, route_id: str) -> dict | None:
        """返回本路线最新未完成指令；旧指令不与新指令同时占据模型注意力。"""
        key = f"{task_id}|{route_id}"
        records = self.steerings_for(agent_key, task_id=task_id)
        if not records:
            return None
        latest = records[-1]
        feedback = (latest.get("feedback") or {}).get(key) or {}
        return None if feedback.get("status") in {"completed", "blocked"} else latest

    def steering_feedback(self, agent_key: str, *, task_id: str, route_id: str,
                          instruction_id: str, status: str, detail: str = "") -> bool:
        """记录投递事实或模型自报结果，不把接收指令冒充已执行。"""
        if status not in {"delivered", "accepted", "completed", "blocked"}:
            return False
        record = self._instructions.get(instruction_id)
        if (record is None or record.get("superseded") or record["agent"] != agent_key
                or (record["task_id"] and record["task_id"] != task_id)):
            return False
        key = f"{task_id}|{route_id}"
        previous = record["feedback"].get(key)
        # 每轮重送不覆盖模型反馈，也不重复产生“已接收”事件。
        if status == "delivered" and previous is not None:
            return True
        feedback = {"task_id": task_id, "route_id": route_id,
                    "status": status, "detail": detail}
        record["feedback"][key] = feedback
        self._persist_instruction(record)
        self._audit.log("ring.steer_feedback", agent_key, {
            "instruction_id": instruction_id, **feedback})
        return True

    # ------------------------------------------------------------ 展示

    def snapshot(self) -> dict[str, Any]:
        """当前台账快照（/state 折入，前端呈现共享与督导状态）。"""
        return {
            "attempts": len(self._attempts),
            "exact_attempts": self.exact.snapshot(),
            # 先复制再遍历（/state 在线程池执行，避开并发登记/写督导）
            "steering": {k: {**v, "feedback": dict(v["feedback"])}
                         for k, v in self._steering.copy().items()},
            "task_steering": {k: {**v, "feedback": dict(v["feedback"])}
                              for k, v in self._task_steering.copy().items()},
        }
