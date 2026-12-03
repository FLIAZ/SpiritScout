"""支持运行时增删节点、依赖检查和失败重排的任务 DAG。"""

from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import urlsplit

from spiritscout.core.exceptions import SpiritScoutError
from spiritscout.core.ids import new_id
from spiritscout.core.models import DAGNode, TaskStatus


@dataclass
class PlanUpsertResult:
    """落图回执：created=真正新建的节点；skipped=被跳过的规划节点与原因。

    updated 为沿用原 ID 修订的节点。跳过/拒绝必须携带原因回执给规划方——静默吞掉会让模型误以为节点
    「在途」而空等（2026-10-16 会话复盘：40+ 轮调度空转根因之一）。
    """
    created: list[DAGNode] = field(default_factory=list)
    skipped: list[dict[str, str]] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)


def _challenge_key(meta: dict | None) -> str:
    """赛题归属键：meta.challenge.id；通用节点（无赛题）为空串。

    去重与依赖绑定按「战术×赛题」判同：多道题并行时同战术节点
    互不吞并，各题的路线只在自己的题内闭环。
    """
    ch = (meta or {}).get("challenge") or {}
    if not isinstance(ch, dict):
        return ""
    return str(ch.get("id") or "")


class TaskDAG:
    def __init__(self) -> None:
        self._nodes: dict[str, DAGNode] = {}

    # ------------------------------------------------------------ 构建

    def add_node(
        self,
        tactic: str,
        title: str,
        *,
        technique: str | None = None,
        depends_on: list[str] | None = None,
        round_created: int = 0,
        meta: dict | None = None,
    ) -> DAGNode:
        node = DAGNode(
            node_id=new_id("dag"), tactic=tactic, title=title, technique=technique,
            depends_on=list(depends_on or []), round_created=round_created, meta=meta or {},
        )
        self._nodes[node.node_id] = node
        return node

    def upsert_from_plan(self, plan_nodes: list[dict], round_no: int,
                         *, updates: list[dict] | None = None) -> PlanUpsertResult:
        """在副本中校验整批变更，成功后才原子应用计划修订、新节点与依赖。"""
        # target 是单目标字段，格式错误应回传规划器，不能当主机发往网络。
        for spec in plan_nodes:
            meta = spec.get("meta") if isinstance(spec.get("meta"), dict) else {}
            for target in (spec.get("target"), meta.get("target")):
                if target is None or target == "":
                    continue
                valid = isinstance(target, str) and not any(c.isspace() for c in target.strip())
                if valid:
                    try:
                        parsed = urlsplit(target if "://" in target else "//" + target)
                        host = parsed.hostname or ""
                        valid = not any(c in host for c in ",;，；、")
                    except ValueError:
                        valid = False
                if not valid:
                    raise SpiritScoutError(
                        f"规划错误：节点「{spec.get('tactic', '')}」的 target 必须是单个目标，"
                        "不能包含地址列表或未编码空白；多个目标请拆成独立节点")
        staged = TaskDAG.from_dict(self.to_dict())
        from spiritscout.agents.master.research_plan import revise

        updated = revise(staged, [] if updates is None else updates)
        created, skipped = staged._upsert_from_plan(plan_nodes, round_no)
        for nid, node in staged._nodes.items():
            if nid in self._nodes:
                self._nodes[nid].depends_on = list(node.depends_on)
                if self._nodes[nid].meta != node.meta:
                    self._nodes[nid].meta = node.meta
                if nid in updated:
                    self._nodes[nid].title = node.title
                    self._nodes[nid].status = node.status
            else:
                self._nodes[nid] = node
        return PlanUpsertResult(
            created=[self._nodes[n.node_id] for n in created], skipped=skipped, updated=updated)

    def _upsert_from_plan(
        self, plan_nodes: list[dict], round_no: int,
    ) -> tuple[list[DAGNode], list[dict[str, str]]]:
        """从元规划输出合并节点（动态重规划：同「战术×赛题」节点不重复建；
        无赛题的通用节点维持原战术维度语义）。

        两遍构建：先建全部新节点、后解析依赖——计划内节点可以互相引用，
        节点在计划中的先后顺序不再决定依赖能否解析（子节点先于父节点
        出现也不丢边）。未知依赖抛 SpiritScoutError（规划错误明确返回，
        不静默丢边）；绑定规则见 _pick_dependency；建完校验环/自依赖，
        校验失败整体回滚本次新建。同一战术被跳过的节点带原因进回执。
        """
        from spiritscout.agents.master.research_plan import (
            contract_basis,
            contract_fields,
            dependency_basis,
        )

        created: list[DAGNode] = []
        skipped: list[dict[str, str]] = []
        pairs: list[tuple[dict, DAGNode]] = []
        work_index: dict[tuple, DAGNode] | None = None

        def work_key(other_meta: dict) -> tuple | None:
            other = other_meta.get('investigation_contract') or {}
            if not isinstance(other, dict) or any(
                    not isinstance(other.get(key, []), list) or any(not isinstance(item, str) for item in other.get(key, []))
                    for key in ('remaining_unknowns', 'evidence_refs', 'capability_refs')):
                return None
            if (not isinstance(other_meta.get('target', ''), str)
                    or any(not isinstance(other.get(key, ''), str) for key in ('next_minimal_experiment', 'conditions'))):
                return None
            return (_challenge_key(other_meta), other_meta.get('target', ''),
                    tuple(sorted(other.get('remaining_unknowns', []))),
                    other.get('next_minimal_experiment'), other.get('conditions', ''),
                    tuple(sorted(other.get('evidence_refs', []))), tuple(sorted(other.get('capability_refs', []))))
        # 第一遍：建节点（依赖先置空）；去重键为「战术×赛题」——
        # 多道题并行时同战术节点各题独立落图，不互相静默吞并。
        for spec in plan_nodes:
            tactic = str(spec.get("tactic", "CUSTOM"))
            if 'independent_verification' in spec and (
                    not isinstance(spec['independent_verification'], str) or not spec['independent_verification'].strip()):
                raise SpiritScoutError('独立复核须说明具体目的')
            ckey = _challenge_key(spec.get("meta"))
            existing = [n for n in self.find_by_tactic(tactic)
                        if _challenge_key(n.meta) == ckey]
            # 历史失败不应让已重建成功的战术每轮再次生成。
            latest = max(enumerate(existing), key=lambda p: (p[1].round_created, p[0]))[1] \
                if existing else None
            if latest and latest.status not in {
                TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.PRUNED,
            }:
                skipped.append({
                    "tactic": tactic,
                    "title": str(spec.get("title", tactic))[:120],
                    "reason": (f"同战术节点已存在（{latest.tactic}"
                               + (f"·赛题 {ckey}" if ckey else "")
                               + f"，状态 {latest.status.value}）"),
                })
                continue
            meta = dict(spec["meta"]) if isinstance(spec.get("meta"), dict) else {}
            if 'priority' in spec:
                if type(spec['priority']) is not int or not 0 <= spec['priority'] <= 100:
                    raise SpiritScoutError('priority 须为 0–100 的整数')
                meta['plan_priority'] = spec['priority']
            if isinstance(spec.get("continue_from"), dict):
                meta["continue_from"] = dict(spec["continue_from"])
            investigation_contract = {
                key: spec[key] for key in (
                    "expected_information", "decision_impact", "why_now",
                    "next_minimal_experiment", "stop_condition",
                ) if isinstance(spec.get(key), str) and spec[key].strip()
            }
            if isinstance(spec.get("evidence_refs"), list):
                investigation_contract["evidence_refs"] = [
                    str(value)[:200] for value in spec["evidence_refs"][:20]
                    if isinstance(value, str)
                ]
            if isinstance(spec.get("historical_evidence_refs"), list):
                investigation_contract["historical_evidence_refs"] = [
                    str(value)[:200] for value in spec["historical_evidence_refs"][:20]
                    if isinstance(value, str)
                ]
            if isinstance(spec.get("unknowns_to_resolve"), list):
                investigation_contract["remaining_unknowns"] = [
                    str(value)[:300] for value in spec["unknowns_to_resolve"][:12]
                    if isinstance(value, str) and value.strip()
                ]
            if isinstance(spec.get("hypothesis_ref"), str) and spec["hypothesis_ref"].strip():
                investigation_contract["hypothesis_ref"] = spec["hypothesis_ref"].strip()[:200]
            if isinstance(spec.get("opportunity_ref"), str) and spec["opportunity_ref"].strip():
                investigation_contract["opportunity_ref"] = spec["opportunity_ref"].strip()[:200]
                investigation_contract["opportunity_revision"] = str(
                    spec.get("opportunity_revision") or "")[:40]
                try:
                    investigation_contract["opportunity_score"] = max(
                        0, min(100, int(spec.get("opportunity_score") or 0)))
                except (TypeError, ValueError):
                    investigation_contract["opportunity_score"] = 0
                if isinstance(spec.get("capability_candidates"), list):
                    investigation_contract["capability_candidates"] = [
                        {
                            key: str(item.get(key) or "")[:240]
                            for key in ("capability", "tactic", "basis", "execution")
                        }
                        for item in spec["capability_candidates"][:8]
                        if isinstance(item, dict)
                    ]
                if isinstance(spec.get("selected_capability"), dict):
                    investigation_contract["selected_capability"] = {
                        key: str(spec["selected_capability"].get(key) or "")[:240]
                        for key in ("capability", "tactic", "basis", "execution")
                    }
            if investigation_contract:
                meta["investigation_contract"] = investigation_contract
            additions = contract_fields({key: spec[key] for key in (
                'success_criteria', 'conditions', 'required_capabilities', 'capability_refs') if key in spec})
            if additions:
                meta['investigation_contract'] = {**meta.get('investigation_contract', {}), **additions}
            # 规划节点可指定本节点的测试目标（多域 SRC 按域拆节点）；
            # 留空则派发时沿用会话目标。
            target = str(spec.get("target") or "").strip()
            if target:
                meta.setdefault("target", target)
            contract = meta.get('investigation_contract') or {}
            if (contract.get('remaining_unknowns') and contract.get('next_minimal_experiment')
                    and not spec.get('independent_verification')):
                if work_index is None:
                    work_index = {}
                    for candidate in self._nodes.values():
                        if candidate.status in {TaskStatus.PENDING, TaskStatus.DISPATCHED, TaskStatus.RUNNING}:
                            key = work_key(candidate.meta)
                            if key is not None:
                                work_index.setdefault(key, candidate)
                duplicate = work_index.get(work_key(meta))
                if duplicate:
                    skipped.append({'tactic': tactic, 'title': str(spec.get('title', tactic)),
                                    'existing_node_id': duplicate.node_id,
                                    'reason': '相同未知、实验、条件与依据已有在途计划；独立复核请明确说明目的'})
                    continue
            if isinstance(spec.get('independent_verification'), str) and spec['independent_verification'].strip():
                meta['independent_verification'] = spec['independent_verification'].strip()
            node = self.add_node(
                tactic, str(spec.get("title", tactic)),
                technique=spec.get("technique"), depends_on=[],
                round_created=round_no, meta=meta,
            )
            created.append(node)
            if work_index is not None:
                key = work_key(node.meta)
                if key is not None:
                    work_index.setdefault(key, node)
            pairs.append((spec, node))
        if not pairs:
            return created, skipped
        try:
            # 第二遍：解析依赖（新建与既有节点都在候选内）
            for spec, node in pairs:
                dep_ids: list[str] = []
                for dt in (spec.get("depends_on") or []):
                    if str(dt) == node.tactic:
                        raise SpiritScoutError(f"规划错误：节点「{node.tactic}」不能依赖自身")
                    target = self._pick_dependency(str(dt), exclude=node)
                    if target is None:
                        raise SpiritScoutError(
                            f"规划错误：节点「{node.tactic}」依赖未知战术 "
                            f"{dt}（depends_on 必须指向计划内或已存在的战术）")
                    dep_ids.append(target.node_id)
                node.depends_on = dep_ids
            replacements = {(node.tactic, _challenge_key(node.meta)): node
                            for node in created}
            for node in self._nodes.values():
                if node.status not in {TaskStatus.PENDING, TaskStatus.DISPATCHED}:
                    continue
                for index, dep_id in enumerate(node.depends_on):
                    dep = self._nodes.get(dep_id)
                    replacement = replacements.get(
                        (dep.tactic, _challenge_key(dep.meta))) if dep else None
                    if (dep and replacement and dep.status in {
                        TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.PRUNED,
                    }):
                        baseline = node.meta.get('dependency_basis', {})
                        if (baseline.get(dep_id) == contract_basis(dep)
                                and contract_basis(dep) == contract_basis(replacement)):
                            baseline[replacement.node_id] = baseline.pop(dep_id)
                        node.depends_on[index] = replacement.node_id
            self._ensure_acyclic(self.all_nodes())
            for _, node in pairs:
                if node.depends_on:
                    node.meta['dependency_basis'] = dependency_basis(self, node)
        except SpiritScoutError:
            for _, node in pairs:                # 整体回滚：坏计划不落半个节点
                self._nodes.pop(node.node_id, None)
            raise
        return created, skipped

    def _pick_dependency(self, tactic: str, exclude: DAGNode) -> DAGNode | None:
        """依赖绑定规则：同战术候选取最新创建且未失败的——失败重建后
        下游绑到重建节点，不被旧失败节点卡死；全部失败仍绑最新（下游
        等待重试完成后解锁，是否重建由复盘层决策）。多赛题并行时优先
        同赛题候选：A 题的后续阶段不绑到 B 题的同名战术节点上（无同题
        候选时才回退全量候选）。"""
        cands = [n for n in self._nodes.values()
                 if n.tactic == tactic and n.node_id != exclude.node_id]
        if not cands:
            return None
        ckey = _challenge_key(exclude.meta)
        same = [n for n in cands if _challenge_key(n.meta) == ckey]
        cands = same or cands
        pool = [n for n in cands if n.status != TaskStatus.FAILED] or cands
        best = pool[0]
        for n in pool[1:]:
            if n.round_created >= best.round_created:
                best = n
        return best

    def _ensure_acyclic(self, new_nodes: list[DAGNode]) -> None:
        """环/自依赖校验（DFS）：新边引入的环会让节点永远无法就绪。"""
        state: dict[str, int] = {}               # 0=未访 1=在栈 2=完成
        stack: list[str] = []

        def visit(node_id: str) -> None:
            mark = state.get(node_id, 0)
            if mark == 1:
                cycle = stack[stack.index(node_id):] + [node_id]
                names = " → ".join(
                    self._nodes[nid].tactic for nid in cycle if nid in self._nodes)
                raise SpiritScoutError(f"规划错误：依赖成环（{names}）")
            if mark == 2:
                return
            state[node_id] = 1
            stack.append(node_id)
            for dep in self._nodes[node_id].depends_on:
                if dep in self._nodes:
                    visit(dep)
            stack.pop()
            state[node_id] = 2

        for node in new_nodes:
            visit(node.node_id)

    # ------------------------------------------------------------ 查询

    def find_by_tactic(self, tactic: str) -> list[DAGNode]:
        return [n for n in self._nodes.values() if n.tactic == tactic]

    def get(self, node_id: str) -> DAGNode | None:
        return self._nodes.get(node_id)

    def ready_nodes(self) -> list[DAGNode]:
        """依赖全部完成且自身待执行的节点（任务下发依据）。"""
        from spiritscout.agents.master.research_plan import needs_review

        ready = []
        for node in self._nodes.values():
            if node.status != TaskStatus.PENDING:
                continue
            if needs_review(node):
                continue
            if all(
                (dep := self._nodes.get(d)) is not None and dep.status == TaskStatus.DONE
                for d in node.depends_on
            ):
                ready.append(node)
        def opportunity_score(node: DAGNode) -> int:
            if 'plan_priority' in node.meta:
                return int(node.meta['plan_priority'])
            contract = node.meta.get("investigation_contract") \
                if isinstance(node.meta, dict) else {}
            try:
                return int((contract or {}).get("opportunity_score") or 0)
            except (TypeError, ValueError):
                return 0

        return sorted(ready, key=lambda node: (-opportunity_score(node), node.round_created))

    def all_nodes(self) -> list[DAGNode]:
        return list(self._nodes.values())

    def mark(self, node_id: str, status: TaskStatus) -> None:
        node = self._nodes[node_id]
        node.status = status

    def attach_task(self, node_id: str, task_id: str) -> None:
        self._nodes[node_id].task_ids.append(task_id)

    # ------------------------------------------------------------ 复盘

    def has_unfinished(self) -> bool:
        return any(
            n.status in (TaskStatus.PENDING, TaskStatus.RUNNING) for n in self._nodes.values()
        )

    def stats(self) -> dict:
        by_status: dict[str, int] = {}
        for n in self._nodes.values():
            by_status[n.status.value] = by_status.get(n.status.value, 0) + 1
        return {"nodes": len(self._nodes), "by_status": by_status}

    def to_dict(self) -> dict:
        return {nid: n.model_dump(mode="json") for nid, n in self._nodes.items()}

    @classmethod
    def from_dict(cls, data: dict) -> TaskDAG:
        dag = cls()
        for nid, nd in data.items():
            dag._nodes[nid] = DAGNode.model_validate(nd)
        return dag
