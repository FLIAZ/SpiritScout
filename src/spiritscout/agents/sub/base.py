"""子 Agent 基类：生成路线、执行工具、更新进度并上报结果。

路线描述交付目标；模型结合任务和现场信息选择执行步骤。"""

from __future__ import annotations

import abc
import asyncio
import dataclasses
import json
import re
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar

from spiritscout.agents.ring import RingLedger, attempt_key
from spiritscout.agents.sub.cache import LocalSharedCache
from spiritscout.agents.sub.health import BranchHealthManager
from spiritscout.blackboard import ConvergenceEngine
from spiritscout.blackboard.store import Blackboard
from spiritscout.bus.base import EventBus
from spiritscout.core.audit import AuditLogger, NullAuditLogger
from spiritscout.core.exceptions import VersionConflict
from spiritscout.core.ids import new_id
from spiritscout.core.models import (
    AgentType,
    BlackboardLayer,
    Event,
    RouteState,
    RunMode,
    Task,
    TaskStatus,
)
from spiritscout.gateway import ModelGateway, chat_decision
from spiritscout.gateway.backends import extract_json
from spiritscout.gateway.context import decision_messages, shared_context
from spiritscout.policy.engine import PolicyEngine
from spiritscout.tools.invocation import ExecutionScope, current_execution_scope
from spiritscout.tools.registry import AgentToolView, ToolRegistry
from spiritscout.tools.search_policy import search_allowed


@dataclass
class RoutePlan:
    """测试路线计划（路线生成器输出）。"""

    name: str
    strategy: str
    steps: list[dict[str, Any]] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class StepResult:
    """单步执行结果（子类 execute_step 返回）。"""

    ok: bool
    value: float = 0.0                       # 本步价值增量 0~1（喂健康度价值分）
    progress_delta: float | None = None  # None 沿用有限步骤进度；0 表示没有目标进度依据。
    findings: list[dict[str, Any]] = field(default_factory=list)
    blockers: list[dict[str, Any]] = field(default_factory=list)
    note: str = ""
    cache_writes: dict[str, Any] = field(default_factory=dict)
    risk_delta: float = 0.0
    detection_signals: int = 0               # 防护拦截信号（WAF/403/429，喂 6.5 风险分）
    tokens_used: int = 0
    final_note: bool = False                 # 收尾结论文本（路线笔记按更长限额保留）


@dataclass
class SubAgentContext:
    """子 Agent 运行上下文（依赖注入）。"""

    bus: EventBus
    blackboard: Blackboard
    convergence: ConvergenceEngine
    gateway: ModelGateway
    tools: ToolRegistry | AgentToolView
    policy: PolicyEngine
    audit: AuditLogger | None = None
    builtin_ctx: dict[str, Any] = field(default_factory=dict)  # guard/limiter 等
    knowledge: Any = None                  # KnowledgeStore（经验库检索接线，None=不接）
    agent_models: dict[str, str] = field(default_factory=dict)  # 按 Agent 绑定模型
    # 环形协同台账：已尝试登记 + 灵枢督导（会话内所有 Agent 共持一份；
    # for_agent 的 dataclasses.replace 共享同一引用）
    ring: RingLedger | None = None
    # 环形共享缓存：同题并行 Agent 的共享现场（已探入口/共享笔记/已夺 Flag）
    # 按命名空间隔离；会话内共持一份，for_agent 的 replace 共享同一引用
    shared_cache: LocalSharedCache | None = None
    # 外部 MCP 工具（mcp__<server>__<tool> → {client, server, tool, schema}）；
    # 会话基建握手拉取、后台续握的活目录（for_agent 生成按角色过滤的活视图）
    mcp_tools: Mapping[str, dict[str, Any]] = field(default_factory=dict)
    # 模型发起的用户询问通道（ask_user 工具的后端：挂起-作答-回传；
    # for_agent 的 replace 共享同一引用）
    questions: Any = None
    # 暂停门：用户暂停时步骤边界挂起（for_agent 的 replace 共享同一引用；
    # None = 无暂停能力，如测试/离线装配）
    pause_gate: Any = None
    journal: Any = None
    mode: RunMode | None = None

    def __post_init__(self) -> None:
        if self.audit is None:
            self.audit = NullAuditLogger()
        if self.ring is None:
            self.ring = RingLedger(self.audit)
        if self.shared_cache is None:
            self.shared_cache = LocalSharedCache(default_ttl_seconds=3600)

    def for_agent(self, agent_key: str) -> SubAgentContext:
        """为角色绑定模型，并收窄工具与 MCP 目录。"""
        model = self.agent_models.get(agent_key, "")
        gateway = self.gateway
        if model:
            from spiritscout.gateway import AgentBoundGateway

            gateway = AgentBoundGateway(self.gateway, model)
        tool_root = (self.tools._registry
                     if isinstance(self.tools, AgentToolView) else self.tools)
        tool_view = AgentToolView(tool_root, agent_key, audit=self.audit)
        return dataclasses.replace(
            self,
            gateway=gateway,
            tools=tool_view,
            builtin_ctx={**self.builtin_ctx, "_image_gateway": gateway},
            mcp_tools=_AgentMcpView(
                self.mcp_tools, tool_view.allows,
                universal=getattr(self.policy, "mode", None) == RunMode.SRC,
            ),
        )


class _AgentMcpView(Mapping):
    """按 Agent 可用性过滤的 MCP 工具活视图。

    会话基建里 MCP 服务器后台续握、就绪一台注册一台（源 dict 实时生长）
    ——活视图让长生命周期 Agent 的目录在下次读取时自然长出新工具，
    无需重建上下文。
    """

    def __init__(self, source: Mapping[str, dict[str, Any]],
                 allowed: Any, *, universal: bool = False) -> None:
        self._source = source
        self._allowed = allowed
        self._universal = universal

    def _visible(self, key: str) -> bool:
        return self._universal or self._allowed(key)

    def __iter__(self) -> Iterator[str]:
        return iter([k for k in self._source if self._visible(k)])

    def __len__(self) -> int:
        return sum(1 for k in self._source if self._visible(k))

    def __getitem__(self, key: str) -> dict[str, Any]:
        if key in self._source and self._visible(key):
            return self._source[key]
        raise KeyError(key)


# 用户询问通道说明（随每次 LLM 决策载荷下发，预算内保底）：模型遇「只有
# 用户能给的输入」可在返回 JSON 里带 ask_user，管道挂起等用户作答后带着
# 答复重裁本决策。问句文案由模型撰写、面向普通用户（不行话缩写）。
_ASK_CHANNEL_NOTE = (
    "ask_user 可携带 blocking_task_ids（依赖答复的任务ID列表）和 block_all_tasks（全队等待）。"
    "默认只阻塞当前任务；共同前置条件应明确依赖任务，用户要求全队等待时设置 block_all_tasks。"
    "【可询问用户】仅当本决策必须依赖只有用户能提供的输入（测试账号/凭据、"
    "登录后操作的请求记录、授权范围裁定）时，在返回 JSON 里加 "
    "\"ask_user\": {\"question\": str, \"options\": [str], \"multiple\": bool, "
    "\"targets\": [{\"target\": str, \"why\": str, \"approved_by\": [授权选项原文]}]}。multiple 仅在选项彼此"
    "不互斥、用户可能同时选多项时设 true（如「接下来优先做哪些独立检查」"
    "「需要开通哪些账号/权限」）；「允许/拒绝」「方案 A/B」这类互斥决策"
    "保持 false（默认单选，点选即提交），多选问题的选项要写成可独立成立的"
    "动作或结论。若问题是在索取账号、密码、验证码、Token、Cookie、请求记录"
    "等具体内容，直接在问句中要求用户填写当前提问卡下方输入框；options 只给"
    "「无法提供/改走未登录测试」等可立即提交的替代决策，不要生成「稍后提供」"
    "「注册好再给」「之后在对话里发送」这类延迟承诺选项。targets 仅在需要"
    "访问当前授权范围外的新目标时给出；why 用"
    "一句话说明它是什么、为什么需要（面向普通用户）；approved_by 列出明确允许该目标的选项原文，拒绝选项不得关联目标。"
    "用户只需选择答复或输入授权说明，不再额外勾选；不要在 targets 里"
    "罗列已在范围内的目标。问题面向普通用户，用平实中文，不用 HAR、PoC 这类"
    "行话缩写（必要处一句话解释）。后端会挂起等用户作答，答复回灌后你重新"
    "给出本决策；没有这类需求就不要加该字段。")


class SubAgent(abc.ABC):
    """探测执行类子 Agent 通用基座（环形对等节点）。"""

    agent_type: AgentType = AgentType.RECON
    route_namespace: str = "routes"
    # LLM 增广路线允许编排的确定性动作白名单：action → 必填字符串字段；
    # 空表 = 本 Agent 不接受 LLM 增广（预算只起截断作用）
    llm_route_actions: ClassVar[dict[str, list[str]]] = {}
    # 健康度剪枝开关：默认开启（低分路线让位高分路线）；逐轮探索型子 Agent
    # 置 False——起步阶段进展分被步数顶摊薄，剪枝会误杀在途调查
    health_prune_enabled: ClassVar[bool] = True

    def __init__(
        self,
        ctx: SubAgentContext,
        *,
        health: BranchHealthManager | None = None,
        default_routes: int = 3,
        max_routes: int = 8,
        enable_llm_planning: bool = True,
    ):
        self.ctx = ctx.for_agent(self.agent_type.value)   # 按名册绑定模型
        self.health_mgr = health or BranchHealthManager(max_routes=max_routes)
        self.default_routes = default_routes
        self.max_routes = max_routes
        self.enable_llm_planning = enable_llm_planning
        # 共享缓存按会话共持：同一会话内各 Agent/路线按命名空间隔离读写，
        # 环形共享现场（ctf_shared 等）因此跨 Agent 可见
        self.cache = self.ctx.shared_cache or LocalSharedCache(default_ttl_seconds=3600)
        self.agent_id = new_id(self.agent_type.value.replace("_", "-"))

    @staticmethod
    def task_effort(task: Task) -> str:
        """任务的思考强度（灵枢按复杂度裁定，取值来自模型自己声明的档位；
        空 = 该任务模型未声明思考强度，用端点默认档）。"""
        return str(getattr(task, "reasoning_effort", "") or "")

    # ------------------------------------------------------------ 主流程

    async def run(self, task: Task) -> dict[str, Any]:
        """任务规划阶段也保留角色归属，路线内部会进一步绑定路线 ID。"""
        token = current_execution_scope.set(dataclasses.replace(
            current_execution_scope.get() or ExecutionScope(),
            task_id=task.task_id, route_id="", agent_id=self.agent_id))
        try:
            return await self._run_task(task)
        finally:
            try:
                close_children = getattr(self, '_close_child_tasks', None)
                if close_children is not None:
                    from spiritscout.core.cleanup import finish_cleanup

                    await finish_cleanup(close_children(task))
            finally:
                getattr(self, "_task_observations", {}).pop(task.task_id, None)
                getattr(self, "_completion_assessments", {}).pop(task.task_id, None)
                current_execution_scope.reset(token)

    async def _run_task(self, task: Task) -> dict[str, Any]:
        """执行一个任务包：路线生成 → 并发执行 → 汇总上报。"""
        task_started = time.perf_counter()
        task.status = TaskStatus.RUNNING
        self.ctx.audit.log("task.start", self.agent_id,
                           {"task_id": task.task_id, "type": task.task_type, "agent_type": self.agent_type.value,
                            "target": task.target, "title": task.payload.get("node_title", "")})
        # 发布回合开始事件，供时间线聚合步骤和结论。
        self.ctx.audit.log("agent.turn", self.agent_id, {
            "task_id": task.task_id, "turn": 1,
            "angle": str(task.payload.get("node_title")
                         or task.payload.get("tactic") or "")[:200],
        })
        if getattr(self.ctx, "blackboard", None) is not None:
            self.ctx.blackboard.write(BlackboardLayer.TASK_STATE, task.task_id,
                {"task": task.model_dump(mode="json"), "routes": []},
                agent_type=self.agent_type, updated_by=self.agent_id, dedup_key=f"task|{task.task_id}")
        plans = await self.plan_routes(task)
        routes = [RouteState(route_id=new_id("route"), task_id=task.task_id, name=p.name)
                  for p in plans]
        # 并发执行各路线（对等并行，无阶段瓶颈）
        # 单条路线异常时收口其余路线，不能在任务已失败后继续留下执行者。
        async with asyncio.TaskGroup() as group:
            for plan, route in zip(plans, routes):
                group.create_task(self._run_route(task, plan, route, routes))
        if any(r.status == TaskStatus.DONE for r in routes):
            task.status = TaskStatus.DONE
        elif any(r.status == TaskStatus.FAILED for r in routes):
            task.status = TaskStatus.FAILED
        elif any(r.status == TaskStatus.PRUNED for r in routes):
            task.status = TaskStatus.PRUNED
        else:
            task.status = TaskStatus.CANCELLED
        summary = self._summarize(task, routes)
        summary["execution_feedback"]["duration_ms"] = round(
            (time.perf_counter() - task_started) * 1000, 3)
        incomplete = self._contract_incomplete_reason(task, summary)
        if task.status == TaskStatus.DONE and not incomplete:
            incomplete = await self._assess_task_completion(task, summary)
        if task.status == TaskStatus.DONE and incomplete:
            task.status = TaskStatus.FAILED
            summary["status"] = task.status.value
            summary["contract_satisfied"] = False
            summary["incomplete_reason"] = incomplete[:500]
            summary["handoff"]["remaining_unknowns"] = list(dict.fromkeys([
                *summary["handoff"].get("remaining_unknowns", []), incomplete[:300],
            ]))[:12]
            self.ctx.audit.log("decision.change", self.agent_id, {
                "action": "task_completion_rejected", "task_id": task.task_id,
                "reason": incomplete[:300],
            })
        self._settle_hypothesis(task, summary)
        getattr(self, "_task_observations", {}).pop(task.task_id, None)
        task.result_summary = summary
        # 任务收尾：各路线最后一条现场笔记拼成可读结论，随事件流上时间线。
        # 已单独发过 agent.conclude 的路线（conclusion_published，如 CTF
        # 解题环收尾）跳过——同一段结论文本重复上时间线，用户看到两遍
        conclude = "；".join(
            f"{r.name}：{r.notes[-1] if r.notes else r.status.value}"
            for r in routes if not r.conclusion_published)[:2000]
        if conclude and getattr(getattr(self.ctx, "policy", None), "mode", None) != RunMode.SRC:
            self.ctx.audit.log("agent.conclude", self.agent_id,
                               {"task_id": task.task_id, "summary": conclude})
        await self._report(task, routes, summary)
        return summary

    def _contract_incomplete_reason(self, task: Task, summary: dict[str, Any]) -> str:
        """角色可按稳定、可证明的交付契约拒绝伪完成；默认不增加规则判断。"""
        return ""

    async def _step_investigate(self, task: Task, step: dict) -> StepResult:
        decision = await self._llm_chat_json("contract_investigation", {
            "target": task.target,
            "instruction": (
                "依据任务目标自主搜集信息、提出假设并选择实验；已有证据直接复用。"
                "重放请求时保留真实方法、请求体、必要参数和身份上下文，按实验目的改变变量。"
                "基线失败、工具故障和缺少条件不等于假设被反驳。"
                "完成后返回 status（completed/partial/blocked）、reason、missing、evidence_refs、"
                "resolved_unknowns、findings；发现安全假设时可返回 hypotheses，每项含 claim、subject、"
                "evidence_refs，按需补充 test_type、expected_signal、counter_signal、next_minimal_experiment、"
                "stop_condition；条件变化重开原假设时附 revalidate_reason 和新增证据。"
                "引用假设时返回 hypothesis_outcome（supporting_signal/refuted/inconclusive）。"
                "漏洞候选 findings 每项含 vuln_type、title、endpoint、parameter、severity、"
                "evidence:[{body_ref,quote,part:body|headers} 或 {execution_id,quote}]；"
                "quote 简短逐字引用实际响应或工具输出。证据形态由漏洞性质决定；"
                "候选仍需独立复测，不能声称已确认。没有发现也可完成调查。"),
        }, task=task, max_user_chars=6000, _allow_ask=True)
        if not isinstance(decision, dict) or decision.get("status") not in {"completed", "partial", "blocked"}:
            return StepResult(ok=False, note="具体调查未获得有效交付，未回退为首页/DNS 基线")
        if not hasattr(self, "_completion_assessments"):
            self._completion_assessments = {}
        self._completion_assessments[task.task_id] = decision
        findings = decision.get("findings")
        if (getattr(getattr(self.ctx, "policy", None), "mode", None) == RunMode.SRC
                and not ("signals" in decision and not findings)):
            from spiritscout.agents.sub.findings import publish_findings

            findings = await asyncio.to_thread(
                publish_findings, self.ctx, task, decision, actor=self.agent_id,
                agent_type=self.agent_type,
                observations=getattr(self, "_task_observations", {}).get(task.task_id, []))
        return StepResult(ok=True, value=0.3, final_note=True,
                          findings=[item for item in findings if isinstance(item, dict)] if isinstance(findings, list) else [],
                          note=str(decision.get("reason") or "调查已交付，等待契约核验"))

    async def _assess_task_completion(self, task: Task, summary: dict[str, Any]) -> str:
        """完成判据由模型核对；运行完路线不是完成调查，受阻不冒充负证据。"""
        contract = task.payload.get("investigation_contract")
        if (getattr(getattr(self.ctx, "policy", None), "mode", None) != RunMode.SRC
                or not self.enable_llm_planning):
            return ""
        assessment = getattr(self, "_completion_assessments", {}).pop(task.task_id, None)
        if assessment is None and not contract:
            return ""
        if assessment is None:
            assessment = await self._llm_chat_json("task_completion", {
                "instruction": (
                    "按任务契约逐项核对实际交付，不以路线结束、脚本数量或 HTTP 200 代替完成。"
                    "只读已有证据，不发新请求。正常基线未到待验证业务分支时，对照不能证明鉴权安全；"
                    "工具失败、正文未读、必要实验未执行应为 blocked/partial，而非目标负证据。"
                    "返回 status（completed/partial/blocked）、reason、missing（未完成判据数组）、"
                    "evidence_refs（实际 inv-*、asset:/topology: 黑板引用或 traffic:记录ID）、resolved_unknowns；"
                    "body_ref/script_ref 用于读取，不代替证据引用。如已有足够证据形成可证伪漏洞假设，"
                    "可同时返回 hypotheses，每项含 claim、subject、evidence_refs；按需补充类型、信号与后续实验。"
                    "条件变化重开原假设时附 revalidate_reason 和新增证据。"
                    "任务引用假设时同时返回 hypothesis_outcome（supporting_signal/refuted/inconclusive）；"
                    "仅有资产/脚本或参数错误不是支持信号。没有漏洞也可 completed，不能为了交付编造假设。"),
                "observations": [{key: value for key, value in item.items() if key != "_result"}
                                 for item in getattr(self, "_task_observations", {}).get(task.task_id, [])[-24:]],
                "delivery": {"findings": summary.get("findings", [])[:40],
                             "handoff": summary.get("handoff", {}),
                             "execution_feedback": summary.get("execution_feedback", {})},
            }, task=task, max_user_chars=6000, _allow_ask=False)
        if not isinstance(assessment, dict) or assessment.get("status") not in {
                "completed", "partial", "blocked"}:
            return "任务完成核验未返回有效结论，不能认定调查契约已完成"
        refs = assessment.get("evidence_refs")
        refs = [value for value in refs if isinstance(value, str) and value.strip()] if isinstance(refs, list) else []
        bb = getattr(self.ctx, "blackboard", None)
        if bb is not None and refs:
            from spiritscout.blackboard.provenance import resolve_source

            workspace = str(self.ctx.builtin_ctx.get('workspace_root') or '')
            with bb.transaction() as conn:
                resolved_refs = [ref for ref in refs if resolve_source(
                    conn, ref, workspace=Path(workspace) if workspace else None).get('resolved')]
            refs = list(dict.fromkeys(resolved_refs))
        assessment = {**assessment, "evidence_refs": refs}
        summary["completion_assessment"] = assessment
        summary["handoff"]["evidence_refs"] = list(dict.fromkeys([
            *summary["handoff"].get("evidence_refs", []), *refs]))[:32]
        missing = assessment.get("missing")
        missing = [str(item)[:300] for item in missing if isinstance(item, str)] if isinstance(missing, list) else []
        summary["handoff"]["remaining_unknowns"] = missing
        resolved = assessment.get("resolved_unknowns")
        if isinstance(resolved, list):
            summary["handoff"]["resolved_unknowns"] = [str(item)[:300] for item in resolved if isinstance(item, str)][:12]
        if bb is not None:
            from spiritscout.blackboard.hypotheses import upsert

            hypotheses = assessment.get("hypotheses")
            for hypothesis in hypotheses[:12] if isinstance(hypotheses, list) else []:
                if not isinstance(hypothesis, dict):
                    continue
                required = ("claim", "subject")
                if not all(isinstance(hypothesis.get(key), str) and hypothesis[key].strip() for key in required):
                    continue
                sources = hypothesis.get("evidence_refs")
                sources = [ref for ref in sources if ref in refs] if isinstance(sources, list) else []
                if not sources:
                    continue
                optional = {key: str(hypothesis.get(key) or "") for key in (
                    "expected_signal", "counter_signal", "next_minimal_experiment", "stop_condition", "revalidate_reason")}
                proposal = {**{key: hypothesis[key] for key in required}, "evidence_refs": sources,
                            "test_type": str(hypothesis.get("test_type") or "unknown"), **optional,
                            "actor": self.agent_id, "agent_type": self.agent_type}
                try:
                    upsert(bb, **proposal)
                except ValueError as exc:
                    if not optional["revalidate_reason"]:
                        raise
                    # 保留新证据，但拒绝无依据的重开；拒绝原因进入交接和审计。
                    summary["handoff"].setdefault("revalidation_rejected", []).append(str(exc))
                    self.ctx.audit.log("hypothesis.revalidation_rejected", self.agent_id, {
                        "task_id": task.task_id, "reason": str(exc),
                    })
                    upsert(bb, **{**proposal, "revalidate_reason": ""})
        if assessment["status"] != "completed" or missing or not refs:
            reason = str(assessment.get("reason") or "调查契约仍有未完成判据")[:500]
            if assessment["status"] == "completed":
                reason = ("调查契约未完成：" + "; ".join(missing))[:500] if missing else "完成声明缺少可追溯证据：" + reason
            if assessment["status"] == "blocked":
                summary["handoff"].setdefault("blockers", []).append({
                    "type": "investigation_incomplete", "description": reason,
                    "prerequisite": "; ".join(missing)[:500], "user_resolvable": False})
            return reason
        summary["contract_satisfied"] = True
        return ""

    def _settle_hypothesis(self, task: Task, summary: dict[str, Any]) -> None:
        """按任务实际交付回写假设；支持信号不等于漏洞已终审。"""
        contract = task.payload.get("investigation_contract")
        contract = contract if isinstance(contract, dict) else {}
        ref = str(contract.get("hypothesis_ref") or "").strip()
        if not ref or getattr(self.ctx, "blackboard", None) is None:
            return
        findings = summary.get("findings") if isinstance(summary.get("findings"), list) else []
        evidence_refs = [str(value)[:200] for value in
                         (summary.get("handoff") or {}).get("evidence_refs", [])
                         if isinstance(value, str)]
        evidence_refs.extend(str(item.get("evidence_ref"))[:200] for item in findings
                             if isinstance(item, dict) and item.get("evidence_ref"))
        blockers = (summary.get("handoff") or {}).get("blockers", [])
        assessment = summary.get("completion_assessment")
        outcome = assessment.get("hypothesis_outcome") if isinstance(assessment, dict) else None
        if (findings and summary.get("contract_satisfied", True)
                and (assessment is None or outcome == "supporting_signal")):
            state, outcome = "supported", "supporting_signal"
            reason = "最小实验产出结构化发现，已形成待复核支持信号"
        elif task.status in {TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.PRUNED}:
            state, outcome = "blocked", task.status.value
            reason = str(summary.get("incomplete_reason") or "任务未完成最小实验")[:500]
        elif blockers:
            state, outcome = "blocked", "prerequisite_missing"
            reason = str(next((item.get("description") or item.get("prerequisite")
                               for item in blockers if isinstance(item, dict)),
                              "最小实验缺少必要前置条件"))[:500]
        elif (outcome == "refuted" and task.status == TaskStatus.DONE
                and summary.get("contract_satisfied") is True
                and assessment.get("status") == "completed" and evidence_refs):
            state, outcome = "refuted", "counter_signal"
            reason = str(assessment.get("reason") or "有效对照反驳当前假设")[:500]
        elif assessment is not None and task.status == TaskStatus.DONE:
            state, outcome, reason = "investigating", "inconclusive", "已完成调查，但证据不足以支持或反驳假设"
        elif task.status == TaskStatus.DONE and summary.get("contract_satisfied", True):
            state, outcome = "investigating", "inconclusive"
            reason = "任务已结束，但没有明确的假设结论；零发现不能关闭假设"
        else:
            state, outcome, reason = "investigating", task.status.value, "假设仍在验证中"
        try:
            from spiritscout.blackboard.hypotheses import transition

            updated = transition(
                self.ctx.blackboard, ref, state=state, reason=reason,
                task_id=task.task_id, evidence_refs=evidence_refs, outcome=outcome,
                actor=self.agent_id, agent_type=self.agent_type,
            )
            summary["hypothesis"] = {
                "hypothesis_ref": updated["hypothesis_ref"],
                "state": state, "outcome": outcome,
            }
        except (ValueError, VersionConflict) as exc:
            self.ctx.audit.log("hypothesis.transition_failed", self.agent_id, {
                "task_id": task.task_id, "hypothesis_ref": ref, "error": str(exc)[:300],
            })

    # ------------------------------------------------------------ 路线生成

    async def plan_routes(self, task: Task) -> list[RoutePlan]:
        """生成差异化路线：交付目标为骨架，主 Agent 预算裁决条数。

        条数语义：task.max_routes 是主 Agent 按复杂度决策的并发预算——
        超出则按模板优先级截断，不足则在声明了动作白名单的子 Agent 上由
        LLM 增广新路线；未指定（None）按模板自然条数。
        情报驱动的动态追加路线在 max_routes 弹性上限内放行（1~8 弹性，6.2）。
        """
        plans = self.route_templates(task)
        if task.max_routes is not None:
            budget = max(1, min(task.max_routes, self.max_routes))
            if len(plans) > budget:
                plans = plans[:budget]
            elif len(plans) < budget and self.enable_llm_planning \
                    and self.llm_route_actions:
                plans = await self._llm_extend_routes(task, plans,
                                                      budget - len(plans))
        plans = plans[: self.max_routes]
        if self.ctx.knowledge is not None:
            self._attach_kb_guidance(task, plans)   # 经验库核验参考接线（3.3.6 联动）
        return plans

    async def _llm_extend_routes(
        self, task: Task, plans: list[RoutePlan], slots: int
    ) -> list[RoutePlan]:
        """LLM 按预算空缺席位增广新路线（动作白名单校验，规则引擎放行）。

        LLM 只可在本 Agent 声明的确定性动作内编排步骤；任何不合规动作/
        字段整条路线丢弃并留痕——LLM 提议、规则放行，不静默执行未校验动作。
        """
        assert self.ctx.audit is not None
        try:
            resp = await chat_decision(
                self.ctx.gateway, [
                    {"role": "system", "content": self._system_prompt()
                      + "\nROLE: route_planner"},
                    {"role": "user", "content": json.dumps({
                        "task": task.task_type, "target": task.target,
                        "world_state": self._world_state(),
                        "existing_routes": [
                            {"name": p.name, "strategy": p.strategy} for p in plans],
                        "allowed_actions": {a: {"required_fields": f}
                                            for a, f in
                                            self.llm_route_actions.items()},
                        "slots": slots,
                        "constraints": (
                            "返回 JSON：{\"new_routes\": [{\"name\": 英文短名, "
                            "\"strategy\": 一句话策略, \"steps\": [{\"action\": "
                            "白名单动作之一, ...参数字段}]}]}。每条新路线是一个"
                            "可核验的交付目标：strategy 写清要产出什么、完成判据"
                            "是什么，steps 只是最小验证动作。必须与既有路线"
                            "思路不同；每条 1~6 步；最多 slots 条。"),
                    }, ensure_ascii=False)},
                ],
                task_type="execution", response_format="json",
                audit=self.ctx.audit, actor=self.agent_id,
                reasoning_effort=self.task_effort(task),
                task=task,
            )
            data = extract_json(resp.content)
        except Exception as exc:  # noqa: BLE001 —— 增广失败保持模板路线
            self.ctx.audit.log("llm.step_fallback", self.agent_id,
                               {"role": "route_planner/extend",
                                "error": str(exc)[:200]})
            return plans
        added: list[RoutePlan] = []
        names = {p.name for p in plans}
        for raw in (data or {}).get("new_routes") or []:
            if len(added) >= slots:
                break
            steps = self._validate_llm_steps(task, raw.get("steps"))
            name = re.sub(r"[^a-z0-9_]+", "_",
                          str(raw.get("name", "")).lower()).strip("_")[:32]
            if not steps or not name or name in names:
                continue
            names.add(name)
            added.append(RoutePlan(name=name,
                                   strategy=str(raw.get("strategy", ""))[:200],
                                   steps=steps))
        if added:
            self.ctx.audit.log("llm.route_extended", self.agent_id, {
                "task_id": task.task_id,
                "added": [p.name for p in added]})
        return [*plans, *added]

    def _validate_llm_steps(self, task: Task, raw_steps: Any) -> list[dict[str, Any]]:
        """LLM 增广路线的步骤校验：动作白名单 + 必填字段 + 长度封顶。"""
        if not isinstance(raw_steps, list):
            return []
        steps: list[dict[str, Any]] = []
        for raw in raw_steps[:6]:
            if not isinstance(raw, dict):
                return []
            action = str(raw.get("action", ""))
            required = self.llm_route_actions.get(action)
            if required is None:
                return []
            step: dict[str, Any] = {"action": action}
            for fname in required:
                value = raw.get(fname)
                if not isinstance(value, str) or not value or len(value) > 300:
                    return []
                step[fname] = value
            steps.append(step)
        return steps

    def _attach_kb_guidance(self, task: Task, plans: list[RoutePlan]) -> None:
        """按战术/技术 + 漏洞类检索经验库，注入**核验参考**（3.3.6 联动）。

        只带核验面信息：前置条件、核验方法、常见坑与合规红线——不带步骤
        序列：怎么走到验证点由执行者按现场证据自定，推送步骤等于规定打法；
        经验库全量条目可经 kb_search 随需检索（CTF 方向），需要时自取。
        """
        kb = self.ctx.knowledge
        tactic = str(task.payload.get("tactic") or "") or None
        technique = str(task.payload.get("technique") or "") or None
        experiences = kb.experiences(tactic_id=tactic, technique_id=technique)[:3]
        hunt_templates: list[dict[str, Any]] = []
        seen: set[str] = set()
        for vuln_class in task.payload.get("vuln_classes") or []:
            for tpl in kb.hunt_templates(vuln_type=str(vuln_class)):
                if tpl["template_id"] not in seen:
                    seen.add(tpl["template_id"])
                    hunt_templates.append(tpl)
        if not experiences and not hunt_templates:
            return
        guidance = {
            "experiences": [
                {"entry_id": e["entry_id"], "title": e["title"],
                 "preconditions": e.get("preconditions", []),
                 "verify_method": e.get("verify_method", "")}
                for e in experiences
            ],
            "hunt_templates": [
                {"template_id": t["template_id"], "scene": t["scene"],
                 "precondition": t.get("precondition", ""),
                 "common_pitfall": t.get("common_pitfall", ""),
                 "compliance_redline": t.get("compliance_redline", "")}
                for t in hunt_templates[:5]
            ],
        }
        for plan in plans:
            plan.meta["kb_guidance"] = guidance
        assert self.ctx.audit is not None
        self.ctx.audit.log("kb.guidance", self.agent_id, {
            "task_id": task.task_id,
            "experiences": [e["entry_id"] for e in experiences],
            "hunt_templates": [t["template_id"] for t in hunt_templates[:5]],
        })

    @abc.abstractmethod
    def route_templates(self, task: Task) -> list[RoutePlan]:
        """子类实现：按任务生成差异化路线模板（≥3 条，覆盖不同技术路径）。"""

    # ------------------------------------------------------------ 路线执行

    async def _run_route(
        self, task: Task, plan: RoutePlan, route: RouteState,
        routes: list[RouteState] | None = None,
    ) -> None:
        token = current_execution_scope.set(dataclasses.replace(
            current_execution_scope.get() or ExecutionScope(),
            task_id=task.task_id, route_id=route.route_id, agent_id=self.agent_id))
        try:
            await self._run_route_inner(task, plan, route, routes)
        finally:
            current_execution_scope.reset(token)

    async def _run_route_inner(
        self, task: Task, plan: RoutePlan, route: RouteState,
        routes: list[RouteState] | None = None,
    ) -> None:
        total_steps = max(len(plan.steps), 1)
        for step_index, step in enumerate(plan.steps):
            if getattr(self.ctx, "questions", None) is not None:
                await self.ctx.questions.wait_for_task(task.task_id)
            # 暂停门：用户暂停时路线在步骤边界挂起（在途步骤跑完才停，
            # 不中断半截工具态）；灵枢对话与审批通道不经此门，照常可用
            delay = self._adaptive_delay(routes or [route])
            if delay:
                await asyncio.sleep(delay)
            if self.ctx.pause_gate is not None:
                await self.ctx.pause_gate.wait()
            # 健康度剪枝门（每步评估；宽限期内不剪，见 BranchHealthManager）
            if self.health_prune_enabled and self.health_mgr.should_prune(route):
                self.health_mgr.prune(route, f"健康度 {route.health:.2f} 低于阈值")
                self.ctx.audit.log("route.pruned", self.agent_id,
                                   {"route": route.name, "health": round(route.health, 3)})
                break
            # 步骤 ID 用于关联开始、结果和执行台账。
            step_id = f"{task.task_id}:{route.name}:{step_index}"
            journal = getattr(self.ctx, "journal", None)
            if journal is not None:
                journal.checkpoint("route", route.route_id, "before_step", {
                    "task": task.model_dump(mode="json"), "route": route.model_dump(mode="json"),
                    "plan": dataclasses.asdict(plan), "step_index": step_index})
            self.ctx.audit.log("agent.tool_call", self.agent_id, {"task_id": task.task_id, "route_id": route.route_id, "calls": [{
                "id": step_id, "name": str(step.get("action", "step")),
                "arguments": {k: v for k, v in step.items() if k != "action"}}]})
            # 低价值历史仅作为共享线索；精确只读请求由工具层合并，不跳过整步推理。
            akey = self._attempt_key(task, step)
            token = current_execution_scope.set(dataclasses.replace(
                current_execution_scope.get() or ExecutionScope(), step_id=step_id, tool_call_id=step_id,
                tool_name=str(step.get("action") or "")))
            try:
                result = await self.execute_step(task, route, plan, step)
            except Exception as exc:  # noqa: BLE001 —— 单步失败如实记录
                result = StepResult(ok=False, note=f"step exception: {exc}")
                self.ctx.audit.log("agent.error", self.agent_id, {
                    "task_id": task.task_id, "route_id": route.route_id,
                    "step": step_id, "error": str(exc)[:300]})
            finally:
                current_execution_scope.reset(token)
            if akey and self.ctx.ring is not None:
                self.ctx.ring.record_attempt(akey, agent_id=self.agent_id,
                    agent_name=self.agent_type.value, action=str(step.get("action", "")),
                    outcome=result.value, note=result.note)
            self.ctx.audit.log("agent.tool_result", self.agent_id, {
                "task_id": task.task_id, "route_id": route.route_id,
                "id": step_id, "ok": result.ok,
                "note": (result.note or "")[:300]})
            self._update_route(route, result, total_steps)
            if journal is not None:
                journal.checkpoint("route", route.route_id, "after_step", {
                    "task": task.model_dump(mode="json"), "route": route.model_dump(mode="json"),
                    "plan": dataclasses.asdict(plan), "step_index": step_index,
                    "result": dataclasses.asdict(result)})
            # 实时进度上报（节流）：拓扑/督导的数据面——路线笔记随步可见
            if routes is not None:
                await self._live_report(task, routes)
            # 本地缓存共享（路线间复用）
            for key, value in result.cache_writes.items():
                self.cache.put(self.route_namespace, key, value)
            # 局部反思：每 3 步复盘一次
            if route.steps_executed % 3 == 0:
                self._reflect(route, plan)
        if route.status == TaskStatus.RUNNING:
            route.status = (TaskStatus.DONE if route.steps_succeeded
                            else TaskStatus.FAILED if route.steps_failed
                            else TaskStatus.CANCELLED)
        # 终评（记录最终健康度）
        self.health_mgr.evaluate(route)

    def _attempt_key(self, task: Task, step: dict) -> str | None:
        """步骤 → 归一化尝试键（仅对产生网络请求的步骤；相对路径补全目标）。"""
        url = step.get("url") or step.get("path")
        if not isinstance(url, str) or not url:
            return None
        if url.startswith("/"):
            url = task.target.rstrip("/") + url
        return attempt_key(str(step.get("method") or "GET"), url, {"action": step.get("action"), "parameters": step})

    _LIVE_INTERVAL = 1.0   # 实时上报节流（秒/任务）

    async def _live_report(self, task: Task, routes: list[RouteState]) -> None:
        """路线状态实时落黑板（任务态记录随步刷新；终态 _report 语义不变）。

        上报失败不拖垮路线（数据面可短暂滞后，终态一定完整）。
        """
        now = time.monotonic()
        live_ts = getattr(self, "_live_ts", {})
        if now - live_ts.get(task.task_id, 0.0) < self._LIVE_INTERVAL:
            return
        live_ts[task.task_id] = now
        self._live_ts = live_ts
        try:
            self.ctx.blackboard.write(
                BlackboardLayer.TASK_STATE,
                task.task_id,
                {"task": task.model_dump(mode="json"),
                 "summary": {"live": True},
                 "routes": [r.model_dump(mode="json") for r in routes]},
                agent_type=self.agent_type,
                updated_by=self.agent_id,
                dedup_key=f"task|{task.task_id}",
            )
        except Exception:  # noqa: BLE001, S110 —— 实时面可滞后，不阻断执行
            pass

    def _update_route(self, route: RouteState, result: StepResult, total_steps: int) -> None:
        route.steps_executed += 1
        route.tokens_used += result.tokens_used
        route.tool_calls += 1
        # 6.5 风险分原料：步骤时间戳（探测频率，滑动窗口上限 60 条）+ 拦截信号
        route.step_times.append(time.monotonic())
        del route.step_times[:-60]
        route.detection_signals += result.detection_signals
        if result.ok:
            route.steps_succeeded += 1
            route.consecutive_failures = 0
            route.value_score = min(route.value_score + result.value, 1.0)
            delta = 1.0 / total_steps if result.progress_delta is None else result.progress_delta
            route.progress = min(route.progress + delta, 1.0)
        else:
            route.steps_failed += 1
            route.consecutive_failures += 1
        route.risk_score = min(route.risk_score + result.risk_delta, 1.0)
        if result.note:
            if result.final_note:
                route.report_notes.append(result.note)
            # 收尾结论是路线最有分量的文本（最终答案与依据），给长限额；
            # 过程笔记只留摘要
            route.notes.append(result.note[:1600] if result.final_note
                               else result.note[:300])
        if result.findings:
            route.findings.extend(
                finding for finding in result.findings
                if isinstance(finding, dict) and finding not in route.findings)
            del route.findings[:-40]
        for blocker in result.blockers:
            normalized = SubAgent._normalize_blocker(blocker)
            if normalized and normalized not in route.blockers:
                route.blockers.append(normalized)
        del route.blockers[:-20]
        self.health_mgr.evaluate(route)

    @staticmethod
    def _adaptive_delay(routes: list[RouteState]) -> float:
        """只有出现 WAF/403/429 等现场信号后才放慢后续步骤。"""
        signals = sum(max(0, int(route.detection_signals)) for route in routes)
        if not signals:
            return 0.0
        recent = sum(len(route.step_times[-6:]) for route in routes)
        return min(1.5, 0.2 * signals + 0.05 * max(0, recent - 4))

    @staticmethod
    def _normalize_blocker(blocker: Any) -> dict[str, Any] | None:
        """收敛角色报告的阻塞；阻塞是行动条件，不是漏洞发现。"""
        if not isinstance(blocker, dict):
            return None
        blocker_type = str(blocker.get("type") or "unknown_prerequisite").strip()[:80]
        description = " ".join(str(blocker.get("description") or "").split())[:500]
        prerequisite = " ".join(str(blocker.get("prerequisite") or "").split())[:500]
        if not description and not prerequisite:
            return None
        alternatives = [str(value).strip()[:120]
                        for value in blocker.get("alternative_capabilities", [])[:12]
                        if isinstance(value, str) and value.strip()]
        refs = [str(value).strip()[:200]
                for value in blocker.get("evidence_refs", [])[:20]
                if isinstance(value, str) and value.strip()]
        return {
            "type": blocker_type,
            "description": description,
            "prerequisite": prerequisite,
            "user_resolvable": blocker.get("user_resolvable") is True,
            "alternative_capabilities": list(dict.fromkeys(alternatives)),
            "evidence_refs": list(dict.fromkeys(refs)),
        }

    def _reflect(self, route: RouteState, plan: RoutePlan) -> None:
        """局部反思与纠错（规则化，毫秒级本地决策）：

        - 连续失败 ≥2 → 记录原因假设并提示后续步骤降风险/换参数；
        - 价值为零且过半 → 提前标记低产（下步剪枝门会拦截）。
        """
        if route.consecutive_failures >= 2:
            route.notes.append(
                f"reflect: 连续失败 {route.consecutive_failures} 次，调整策略（降速/换参数）"
            )
            route.risk_score = min(route.risk_score + 0.1, 1.0)  # 失败后提速重试会抬升暴露风险
        elif route.steps_executed >= 3 and route.value_score == 0:
            route.notes.append("reflect: 3 步无有效产出，进入低产观察")

    # ------------------------------------------------------------ 汇总上报

    def _summarize(self, task: Task, routes: list[RouteState]) -> dict[str, Any]:
        conclusions = [{"route": route.name, "text": route.notes[-1]}
                       for route in routes if route.notes]
        contract = task.payload.get("investigation_contract")
        contract = contract if isinstance(contract, dict) else {}
        summary = {
            "task_id": task.task_id,
            "agent_id": self.agent_id,
            "agent_type": self.agent_type.value,
            "routes_total": len(routes),
            "routes_done": sum(1 for r in routes if r.status == TaskStatus.DONE),
            "routes_pruned": sum(1 for r in routes if r.status == TaskStatus.PRUNED),
            "routes_failed": sum(1 for r in routes if r.status == TaskStatus.FAILED),
            "routes_cancelled": sum(1 for r in routes if r.status == TaskStatus.CANCELLED),
            "status": task.status.value,
            "cache_stats": self.cache.stats(),
            "route_health": {r.name: round(r.health, 3) for r in routes},
            "execution_feedback": {
                "tool_calls": sum(r.tool_calls for r in routes),
                "detection_signals": sum(r.detection_signals for r in routes),
                "adaptive_pacing": (
                    "slow_down" if sum(r.detection_signals for r in routes) >= 2
                    else "cautious" if any(r.detection_signals for r in routes)
                    else "normal"),
            },
            "findings": [finding for route in routes for finding in
                         getattr(route, "findings", [])],
        }
        blockers: list[dict[str, Any]] = []
        for route in routes:
            for blocker in getattr(route, "blockers", []):
                normalized = SubAgent._normalize_blocker(blocker)
                if normalized and normalized not in blockers:
                    blockers.append(normalized)
        evidence_refs = [str(value)[:200] for value in
                         contract.get("evidence_refs", [])[:20]
                         if isinstance(value, str)]
        workspace = str((getattr(getattr(self, "ctx", None), "builtin_ctx", None) or {}).get(
            "workspace_root") or "")
        current_session = Path(workspace).name if workspace else ""
        # 历史资产可作为规划依据，但不能在新任务交接中冒充本轮证据。
        evidence_refs = [ref for ref in evidence_refs
                         if not ref.startswith("sess-")
                         or not current_session or ref.startswith(current_session + ":")]
        summary["handoff"] = {
            "opportunity_ref": str(contract.get("opportunity_ref") or "")[:200],
            "opportunity_revision": str(contract.get("opportunity_revision") or "")[:40],
            "opportunity_score": int(contract.get("opportunity_score") or 0),
            # 自由文本总结可能混有猜测和无效阴性，不能自动成为下一任务的事实。
            "established_facts": [],
            "reported_conclusions": conclusions,
            "resolved_unknowns": [str(value)[:300] for value in
                                  contract.get("resolved_unknowns", [])[:12]
                                  if isinstance(value, str)],
            "remaining_unknowns": [str(value)[:300] for value in
                                   contract.get("remaining_unknowns", [])[:12]
                                   if isinstance(value, str)],
            "evidence_refs": evidence_refs,
            "expected_information": str(contract.get("expected_information") or "")[:500],
            "decision_impact": str(contract.get("decision_impact") or "")[:500],
            "next_minimal_experiment": str(contract.get("next_minimal_experiment") or "")[:500],
            "stop_condition": str(contract.get("stop_condition") or "")[:500],
            "blockers": blockers[:20],
        }
        return summary

    async def _report(
        self, task: Task, routes: list[RouteState], summary: dict[str, Any]
    ) -> None:
        """上报：任务状态写黑板任务状态层 + 结果事件发布总线。"""
        assert self.ctx.audit is not None
        report = None
        if getattr(getattr(self.ctx, "policy", None), "mode", None) == RunMode.SRC:
            from spiritscout.agents.report.task_reports import (
                index_task_report,
                save_task_report,
            )

            report = save_task_report(Path(self.ctx.builtin_ctx["workspace_root"]),
                                      task, routes, summary, actor=self.agent_id)
            index_task_report(self.ctx.blackboard, report, task, summary, actor=self.agent_id)
            self.ctx.audit.log("file.shared", self.agent_id, report)
        self.ctx.blackboard.write(
            BlackboardLayer.TASK_STATE,
            task.task_id,
            {"task": task.model_dump(mode="json"), "summary": summary,
             "routes": [r.model_dump(mode="json") for r in routes]},
            agent_type=self.agent_type,
            updated_by=self.agent_id,
            dedup_key=f"task|{task.task_id}",
        )
        self.ctx.audit.log(f"task.{task.status.value}", self.agent_id,
                           {"task_id": task.task_id, "summary": summary,
                            **({"report": report} if report else {}),
                            "conclusions": ([] if report else
                                            [{"route": r.name, "text": r.notes[-1]}
                                             for r in routes if r.notes])})
        await self.ctx.bus.publish(Event(
            topic="task.result", data_id=task.task_id, source=self.agent_id,
            payload={"agent_type": self.agent_type.value, "summary": summary},
        ))

    # ------------------------------------------------------------ LLM 步骤决策

    async def _llm_chat_json(self, role: str, user_obj: dict[str, Any],
                             *, max_user_chars: int = 6000,
                             timeout_seconds: int | None = None,
                             reasoning_effort: str = "",
                             task: Task | None = None,
                             _allow_ask: bool = True) -> dict[str, Any] | None:
        """云端 LLM 决策调用（JSON 应答）；不可用/解析失败 → None（调用方回退规则）。

        模型未返回有效决策时由调用方明确降级或报告阻塞，不把执行失败当作调查完成。
        timeout_seconds 透传网关：重推理角色（如解题环）须放宽单次调用硬顶。
        task 非空时把灵枢任务包携带的任务意图（mission/node_title）并入
        决策上下文——开局提示词只进灵枢，执行者从任务包知道自己服务于
        什么目标、交付什么。
        ask 通道：决策可带 ask_user 向用户提问（挂起等答、答复回灌重裁），
        见 _settle_ask；重裁调用经 _allow_ask=False 关闭再问（至多一问）。
        """
        if not self.enable_llm_planning:
            return None
        assert self.ctx.audit is not None
        broker = getattr(self.ctx, "questions", None)
        if broker is not None and task is not None:
            await broker.wait_for_task(task.task_id)
        if task is not None:
            intent = {"mission": str(task.payload.get("mission", ""))[:600],
                      "node": str(task.payload.get("node_title", ""))[:120]}
            contract = task.payload.get("investigation_contract")
            if isinstance(contract, dict) and contract:
                intent["investigation_contract"] = contract
            rules = str(task.payload.get("rules", "")).strip()
            if rules:
                intent["rules"] = rules
            intent = {k: v for k, v in intent.items() if v}
            if intent:
                user_obj = {**user_obj, "task_intent": intent}
        if task is not None and task.payload.get("source_context"):
            user_obj = {**user_obj, "source_context": task.payload["source_context"]}
        world = self._world_state()
        if world:
            user_obj = {**user_obj, "world_state": world}
        # JSON 决策调用无会话记忆：当前指令每次带入，不能由同类型共享实例
        # 的全局水位把其他任务、路线尚未读到的指令提前消费。
        steering = (self.ctx.ring.steerings_for(
            self.agent_type.value, task_id=task.task_id if task else "")
            if self.ctx.ring is not None else [])
        if steering:
            user_obj = {**user_obj, "灵枢当前指令": steering}
        # 后续执行读取最新持久化事实；业务建模本身仍以本次直接观测为准。
        if task is not None and role != "business_analyst" and "business_context" not in user_obj:
            shared = shared_context(getattr(self.ctx, "blackboard", None))
            if shared:
                user_obj = {**user_obj, "shared_context": shared}
        # 询问通道说明单独保留，观察数据按完整结构缩减，不能截断 JSON。
        budget = max_user_chars - (len(_ASK_CHANNEL_NOTE) if _allow_ask else 0)

        from spiritscout.gateway.context import decision_memory

        execution = current_execution_scope.get() or ExecutionScope()
        memory_key = f"{task.task_id if task else 'local'}:{execution.route_id}:{role}"
        from spiritscout.gateway.progress import (
            EXPLORATION_PROGRESS_GUIDANCE,
            JSON_PROGRESS_GUIDANCE,
        )

        src_common = getattr(getattr(self.ctx, "policy", None), "mode", None) == RunMode.SRC
        user_obj = {**user_obj, 'exploration_display': (
            JSON_PROGRESS_GUIDANCE if src_common else EXPLORATION_PROGRESS_GUIDANCE)}
        from spiritscout.agents.profiles import get_profile
        from spiritscout.tools.background import NAMES as BACKGROUND_NAMES
        from spiritscout.tools.background import SCHEMAS as BACKGROUND_SCHEMAS
        from spiritscout.tools.cve import SCHEMA as CVE_SCHEMA
        from spiritscout.tools.cyberchef import NAMES as CYBERCHEF_NAMES
        from spiritscout.tools.cyberchef import SCHEMAS as CYBERCHEF_SCHEMAS
        from spiritscout.tools.images import SCHEMA as IMAGE_SCHEMA
        from spiritscout.tools.spec import ToolResult
        from spiritscout.tools.web_search import SEARCH_SCHEMA
        from spiritscout.traffic.tools import NAMES as TRAFFIC_NAMES
        from spiritscout.traffic.tools import SCHEMAS as TRAFFIC_SCHEMAS

        cve_allowed = get_profile(self.agent_type).allows_tool('cve_lookup')
        local_allowed = get_profile(self.agent_type).allows_tool('cyberchef_bake')
        traffic_allowed = src_common or get_profile(self.agent_type).allows_tool('traffic_search')
        background_allowed = get_profile(self.agent_type).allows_tool('sandbox_exec')
        if role == 'task_completion':
            cve_allowed = local_allowed = background_allowed = False
        http_allowed = (src_common or get_profile(self.agent_type).allows_tool('http_probe')) and role != 'task_completion'
        investigation = role == 'contract_investigation'
        from spiritscout.tools.http_responses import SCHEMA as RESPONSE_SCHEMA
        from spiritscout.tools.js_intel import SCHEMA as JS_READ_SCHEMA

        evidence_names = {"http_response_read", "js_source_read"}
        evidence_allowed = src_common or get_profile(self.agent_type).allows_tool('http_response_read')
        local_contract = (
            '\n需要编码解码、字节转换或查看本地图片时，本轮仅输出 '
            '{"local_tool":{"name":"cyberchef_operations、cyberchef_bake 或 view_image","arguments":{工具参数}}}。'
            '收到 local_observations 后继续原约定 JSON 决策；本地转换不是新的目标请求或独立复测。参数契约：'
            + json.dumps([*CYBERCHEF_SCHEMAS, IMAGE_SCHEMA], ensure_ascii=False)
        ) if local_allowed else ''
        if traffic_allowed:
            local_contract += ('\n可通过 local_tool 调用当前会话只读流量工具，检索和读取已采集证据，不发出新的目标请求。参数契约：'
                               + json.dumps(TRAFFIC_SCHEMAS, ensure_ascii=False))
        if http_allowed and not investigation:
            local_contract += (
                '\n需要补取当前明确授权范围内的原始 HTTP 证据时，可输出 '
                '{"local_tool":{"name":"http_probe","arguments":{"url":"https://...",'
                '"method":"GET 或 HEAD","max_redirects":0}}}。只允许 GET/HEAD；不得用它扩展到'
                '用户未明确提供或未批准的域名。')
        if evidence_allowed:
            local_contract += ('\n完整正文已保存时优先按 body_ref 或 script_ref 分页读取、搜索，不重复下载。'
                               '通过 local_tool 调用，参数契约：'
                               + json.dumps([RESPONSE_SCHEMA, JS_READ_SCHEMA], ensure_ascii=False))
        history_allowed = (getattr(getattr(self.ctx, "policy", None), "mode", None) == RunMode.SRC
                           and role != "task_completion")
        if history_allowed:
            local_contract += '\n历史档案按需通过 skill_requests 调用 history_lookup；不会自动把旧观察并入当前事实。'
        if investigation:
            from spiritscout.tools.catalog import MCP_PROXY_SCHEMAS

            network_tools = ''.join(
                f'{name}（{parameters}）、' for name, parameters in (
                    ('dns_resolve', 'host'), ('tcp_scan', 'host、ports 整数数组'))
                if get_profile(self.agent_type).allows_tool(name))
            local_contract += ('\n通过 local_tool 执行调查，可调用 '
                               'http_probe（url、method、params 查询参数、data 请求体、headers、secret_headers、'
                               'secret_cookies、secret_params、max_redirects、refresh、action）、'
                               + network_tools + '仅使用当前角色允许的工具。非 GET/HEAD/OPTIONS '
                               '必须显式声明 action（只读验证为 analysis，写入为 intrusive_write；其他危险类别如实声明），'
                               '不能因 HTTP 工具标为只读就省略。HTTP 方法由实验决定，'
                               '所有动作仍经过现有范围与审批策略；工具可达和 DNS 关联不构成扩围授权。'
                               '浏览器及其他外部能力按需通过 mcp_search 查询、mcp_call 调用，不注入全目录。契约：'
                               + json.dumps(MCP_PROXY_SCHEMAS, ensure_ascii=False, separators=(',', ':')))
        if local_contract:
            local_contract += ('\n本地调用统一格式：{"local_tool":{"name":"工具名","arguments":{工具参数}}}。'
                               '每次一项调用；不要使用 calls 数组或把工具名当作对象键。')
        if background_allowed:
            local_contract += ('\n持续 Shell 使用 shell_start；有其他独立工作时使用 shell_watch 注册输出条件后继续推进，通知自动回灌；仅在当前分支确实依赖结果时 shell_wait，其他 Agent 不受影响。task_wait 用于定时挂起，不要轮询。收尾前确认后台工作结果或明确停止，不得把运行中当作成功。参数契约：'
                               + json.dumps(BACKGROUND_SCHEMAS, ensure_ascii=False))

        search_contract = (
            "\n如果需要先查证公开资料，本轮仅输出 {\"web_search\": {检索参数}}，"
            "收到 search_observations 后继续原约定 JSON 决策。参数契约："
            + json.dumps(SEARCH_SCHEMA["function"]["parameters"], ensure_ascii=False)
        )
        if not search_allowed(self.ctx) or role == 'task_completion':
            search_contract = ""
        if cve_allowed:
            search_contract += ('\n需要漏洞情报时仅输出 {"local_tool":{"name":"cve_lookup","arguments":{参数}}}；'
                                '比赛模式也可查本地记录，不联网。参数契约：' + json.dumps(CVE_SCHEMA, ensure_ascii=False))
        async def read_traffic(name: Any, arguments: Any) -> dict[str, Any] | None:
            # 兼容模型把只读流量工具放入 skill_requests；仍走当前角色的工具授权。
            if not isinstance(name, str) or name not in TRAFFIC_NAMES | evidence_names:
                return None
            if not isinstance(arguments, dict) or not (
                    traffic_allowed and name in TRAFFIC_NAMES or evidence_allowed and name in evidence_names):
                return {"ok": False, "error": "当前角色不可调用该流量工具或参数不是对象"}
            result = await self.ctx.tools.call(name, arguments, **self.ctx.builtin_ctx)
            return {"ok": result.ok, "note": result.stdout or result.failure_reason(),
                    "result": result.parsed}

        observations: list[dict[str, Any]] = []
        local_observations: list[dict[str, Any]] = []
        try:
            while True:
                if getattr(self.ctx, "questions", None) is not None and task is not None:
                    await self.ctx.questions.wait_for_task(task.task_id)
                    user_obj = {**user_obj, "world_state": self._world_state()}
                pause_gate = getattr(self.ctx, "pause_gate", None)
                if pause_gate is not None:
                    await pause_gate.wait()
                from spiritscout.tools.background import take_notifications

                ready = take_notifications(self.ctx.builtin_ctx.get("workspace_root", ""), self.agent_id,
                    self.ctx.builtin_ctx.get("workspace_scope", ""))
                if ready:
                    local_observations.append({"name":"background_notifications", "result":ready})
                ring = getattr(self.ctx, 'ring', None)
                plan_revision = task.payload.get('plan_revision', 0) if task else 0
                if ring and task:
                    hints = ring.hints_for(task.task_id)
                    if hints:
                        user_obj = {**user_obj, 'mentor_hints': hints}
                if plan_revision and task:
                    user_obj = {**user_obj, 'current_plan_contract': task.payload.get('investigation_contract', {})}
                live_steering = ring.steerings_for(self.agent_type.value, task_id=task.task_id) if ring and task else []
                seen_instructions = {row['id'] for row in live_steering}
                if live_steering:
                    user_obj = {**user_obj, '灵枢当前指令': live_steering}
                if getattr(self.ctx, 'mode', None) == RunMode.COMPETITION:
                    from spiritscout.gateway.normal_context import project_observations

                    budget_for = getattr(self.ctx.gateway, 'context_budget', None)
                    observation_budget = budget_for(task_type='execution') if callable(budget_for) else None
                    project_observations(getattr(self.ctx, 'blackboard', None), local_observations,
                        budget=observation_budget, actor=self.agent_id, task_id=task.task_id if task else '')
                resp = await chat_decision(
                    self.ctx.gateway,
                    decision_messages(self._system_prompt() + f"\nROLE: {role}" + search_contract + local_contract
                                      + ("\n" + _ASK_CHANNEL_NOTE if _allow_ask else ""),
                                      {**user_obj, **({"search_observations": observations} if observations else {}),
                                       **({"local_observations": local_observations} if local_observations else {})},
                                      max(budget, 500) + len(json.dumps([observations, local_observations], ensure_ascii=False))),
                    audit=self.ctx.audit, actor=self.agent_id,
                    memory=decision_memory(self, memory_key),
                    local_tool_handler=read_traffic,
                    task_type="execution", response_format="json",
                    timeout_seconds=timeout_seconds,
                    reasoning_effort=reasoning_effort,
                )
                data = extract_json(resp.content)
                if not isinstance(data, dict):
                    return None
                if task and plan_revision != task.payload.get('plan_revision', 0):
                    local_observations.append({'name': 'plan_changed',
                        'result': '生成期间计划判据已修订，旧提案未执行；按最新契约继续。'})
                    continue
                if ring and task and any(row['id'] not in seen_instructions for row in ring.steerings_for(
                        self.agent_type.value, task_id=task.task_id)):
                    local_observations.append({'name': 'instruction_changed',
                        'result': '生成期间收到新指导，旧提案未执行；先处理最新指令。'})
                    continue
                local_request = data.get('local_tool')
                if isinstance(local_request, dict):
                    name = local_request.get('name')
                    arguments = local_request.get('arguments')
                    # 本地工具协议允许模型省略空参数对象。统一补成空字典，
                    # 让工具自身返回可修复的参数错误，而不是把调用归类为工具不可用。
                    if arguments is None:
                        arguments = {}
                    mcp_search = investigation and name == 'mcp_search'
                    if investigation and name == 'mcp_call' and isinstance(arguments, dict):
                        name, arguments = arguments.get('name'), arguments.get('arguments')
                    call_id = new_id('local')
                    detail = {'task_id': task.task_id if task else '', 'route_id': execution.route_id}
                    self.ctx.audit.log('agent.tool_call', self.agent_id, {**detail,
                        'calls': [{'id': call_id, 'name': name, 'arguments': arguments}]})
                    if (not isinstance(name, str) or not isinstance(arguments, dict)
                            or not ((local_allowed and name in CYBERCHEF_NAMES | {"view_image"})
                                    or (traffic_allowed and name in TRAFFIC_NAMES)
                                    or (evidence_allowed and name in evidence_names)
                                    or (investigation and name == 'dns_resolve'
                                        and get_profile(self.agent_type).allows_tool(name))
                                    or (investigation and name == 'tcp_scan'
                                        and get_profile(self.agent_type).allows_tool(name))
                                    or (investigation and name in (getattr(self.ctx, 'mcp_tools', None) or {}))
                                    or mcp_search
                                    or (http_allowed and name == 'http_probe'
                                        and (investigation or str(arguments.get('method', 'GET')).upper() in {'GET', 'HEAD'}))
                                    or (background_allowed and name in BACKGROUND_NAMES)
                                    or (cve_allowed and name == "cve_lookup"))):
                        result = ToolResult(tool=str(name), ok=False,
                                            error='local_tool 只接受当前角色可用的本地工具和参数对象')
                    else:
                        token = current_execution_scope.set(dataclasses.replace(
                            execution, task_id=task.task_id if task else '', agent_id=self.agent_id,
                            tool_call_id=call_id, tool_name=name))
                        try:
                            if mcp_search:
                                from spiritscout.tools.catalog import search_mcp_tools

                                catalog = search_mcp_tools(getattr(self.ctx, 'mcp_tools', None) or {},
                                    str(arguments.get('query') or ''), offset=int(arguments.get('offset') or 0),
                                    limit=int(arguments.get('limit') or 3))
                                result = ToolResult(tool='mcp_search', ok=True, stdout=json.dumps(catalog, ensure_ascii=False))
                            else:
                                if name in {'shell_wait', 'task_wait'} and ring and task:
                                    work = asyncio.create_task(self.ctx.tools.call(name, arguments, **self.ctx.builtin_ctx))
                                    guidance = asyncio.create_task(ring.wait_for_steering(
                                        self.agent_type.value, task_id=task.task_id, seen_ids=seen_instructions))
                                    try:
                                        done, _ = await asyncio.wait({work, guidance}, return_when=asyncio.FIRST_COMPLETED)
                                        if work in done:
                                            result = work.result()
                                        else:
                                            result = ToolResult(tool=name, ok=True, stdout=(
                                                '有本任务的新指导，已结束等待；后台进程尚未停止，先核对新要求，'
                                                '需要停止时调用 shell_stop。'))
                                    finally:
                                        for pending in (work, guidance):
                                            if not pending.done():
                                                pending.cancel()
                                        await asyncio.gather(work, guidance, return_exceptions=True)
                                else:
                                    result = await self.ctx.tools.call(name, arguments, **self.ctx.builtin_ctx)
                        finally:
                            current_execution_scope.reset(token)
                    text = result.stdout or result.failure_reason()
                    self.ctx.audit.log('agent.tool_result', self.agent_id, {**detail,
                        'id': call_id, 'name': name, 'ok': result.ok, 'result': text,
                        'invocation_id': result.invocation_id, **result.parsed})
                    metadata_keys = ("body_ref", "body_path", "body_sha256", "body_chars", "saved_body_bytes",
                                     "body_truncated", "download_complete", "response_is_partial", "final_url",
                                     "status_code", "content_type", "script_ref", "ips", "proxy_virtual")
                    observation = {'name': name, 'ok': result.ok, 'result': text,
                                   'invocation_id': result.invocation_id,
                                   'source_invocation_id': result.source_invocation_id,
                                   **{key: result.parsed[key] for key in metadata_keys if key in result.parsed}}
                    observer = getattr(self, '_observe_investigation_tool', None)
                    if investigation and task is not None and observer is not None:
                        observation.update(await asyncio.to_thread(observer, task, name, arguments, result))
                    local_observations.append(observation)
                    if task is not None:
                        if not hasattr(self, '_task_observations'):
                            self._task_observations = {}
                        self._task_observations.setdefault(task.task_id, []).append({
                            'name': name, 'arguments': arguments, 'ok': result.ok,
                            'invocation_id': result.invocation_id, 'source_invocation_id': result.source_invocation_id,
                            '_result': text, 'evidence_refs': observation.get('evidence_refs', []),
                            **{key: result.parsed[key] for key in metadata_keys if key in result.parsed}})
                    continue
                request = data.get("web_search")
                if not isinstance(request, dict):
                    break
                call_id = new_id("search")
                detail = {"task_id": task.task_id if task else "", "route_id": execution.route_id}
                self.ctx.audit.log("agent.tool_call", self.agent_id, {**detail,
                    "calls": [{"id": call_id, "name": "web_search", "arguments": request}]})
                if search_allowed(self.ctx) and role != "task_completion":
                    result = await self.ctx.tools.call("web_search", request, **self.ctx.builtin_ctx)
                else:
                    result = ToolResult(tool="web_search", ok=False, error="智能体模式禁止公开网页搜索")
                self.ctx.audit.log("agent.tool_result", self.agent_id, {**detail,
                    "id": call_id, "name": "web_search", "ok": result.ok,
                    "result": result.stdout or result.failure_reason(), **result.parsed})
                observations.append({"query": request.get("query"), "ok": result.ok,
                                     "result": result.stdout or result.failure_reason()})
            return await self._settle_ask(
                data, role=role, user_obj=user_obj,
                max_user_chars=max_user_chars,
                timeout_seconds=timeout_seconds,
                reasoning_effort=reasoning_effort, task=task,
                allow_ask=_allow_ask)
        except Exception as exc:  # noqa: BLE001 —— 降级为规则骨架，不阻断（留痕可见）
            self.ctx.audit.log("llm.step_fallback", self.agent_id,
                               {"role": role, "error": str(exc)[:200]})
            return None

    async def _settle_ask(self, data: dict[str, Any], *, role: str,
                          user_obj: dict[str, Any], max_user_chars: int,
                          timeout_seconds: int | None,
                          reasoning_effort: str,
                          task: Task | None,
                          allow_ask: bool = True) -> dict[str, Any] | None:
        """决策里的 ask_user 落地：向用户发问（挂起等答），答复回灌重裁本决策。

        会话停止/用户未给明确答复 → 按模型原决策继续（与 CTF ask_user 同
        语义，问题不可代答也不阻塞收尾）；会话未接询问通道时剥除该字段并
        留痕——提示词承诺过的能力缺通道时至少可见。答复有效则带着答复重新
        发起同参决策，重裁调用不再开放提问（一轮决策至多一问，防循环）。
        """
        ask = data.pop("ask_user", None)
        if not allow_ask:
            # 重裁不再开放提问：一轮决策至多一问，防问答循环
            return data
        if not isinstance(ask, dict) or not str(ask.get("question") or "").strip():
            return data
        assert self.ctx.audit is not None
        question = str(ask["question"]).strip()[:2000]
        options = [str(o).strip()[:200] for o in (ask.get("options") or [])[:6]
                   if str(o).strip()]
        from spiritscout.policy.questions import normalize_targets
        targets = normalize_targets(ask.get("targets"))
        multiple = bool(ask.get("multiple"))
        broker = self.ctx.questions
        if broker is None:
            self.ctx.audit.log("agent.ask_user", self.agent_id, {
                "role": role, "question": question[:300],
                "note": "会话未接询问通道，按原决策继续"})
            return data
        self.ctx.audit.log("agent.ask_user", self.agent_id, {
            "role": role, "question": question[:500],
            "options": options, "multiple": multiple, "targets": targets})
        result = await broker.ask(self.agent_type.value, question, options, targets,
                                  multiple=multiple, blocking_task_ids=ask.get("blocking_task_ids"),
                                  block_all_tasks=ask.get("block_all_tasks", False))
        answer = str(result.get("answer") or "").strip()
        added = result.get("scope_added") or []
        self.ctx.audit.log("agent.ask_answered", self.agent_id, {
            "role": role, "answer": answer[:300], "scope_added": added})
        if result.get("cancelled") or not answer:
            return data
        return await self._llm_chat_json(
            role, {**user_obj, "用户答复": {
                "question": question, "answer": answer, "scope_added": added}},
            max_user_chars=max_user_chars, timeout_seconds=timeout_seconds,
            reasoning_effort=reasoning_effort, task=task, _allow_ask=False)

    # ------------------------------------------------------------ 提示词

    def _system_prompt(self) -> str:
        """稳定 system prompt：授权等运行时事实在 world_state 片段里更新。"""
        from spiritscout.agents.profiles import agent_system_prompt

        prompt = agent_system_prompt(self.agent_type, allow_search=search_allowed(self.ctx),
                                     mode=getattr(getattr(self.ctx, "policy", None), "mode", None))
        if getattr(self.ctx, "mode", None) == RunMode.COMPETITION:
            from spiritscout.competition import competition_solver_prompt

            prompt += "\n" + competition_solver_prompt()
        return prompt

    def _world_state(self) -> dict[str, Any]:
        from spiritscout.gateway.world_state import snapshot

        guard = getattr(getattr(self.ctx, "policy", None), "guard", None)
        return snapshot(guard=guard, blackboard=getattr(self.ctx, "blackboard", None), references=True)

    @abc.abstractmethod
    async def execute_step(
        self, task: Task, route: RouteState, plan: RoutePlan, step: dict[str, Any]
    ) -> StepResult:
        """子类实现：执行单步（工具调用/分析/写入黑板）。"""
