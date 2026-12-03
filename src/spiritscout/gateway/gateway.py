"""模型调用、路由、主备切换与 Token 用量统计。

多模型协作调用位于 gateway.collab。"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any

from spiritscout import __version__
from spiritscout.config.settings import GatewayConfig, ModelEntry
from spiritscout.core.audit import AuditLogger, NullAuditLogger
from spiritscout.core.exceptions import SpiritScoutError
from spiritscout.core.pause import PauseGate
from spiritscout.gateway.attempts import AttemptTrace, current_attempt_trace
from spiritscout.gateway.backends import (
    ChatBackend,
    DeltaCallback,
    LiteLLMBackend,
    MockBackend,
    backend_for,
    emit_delta,
    extract_json,
)
from spiritscout.gateway.cache import PrefixTracker, cache_summary
from spiritscout.gateway.capabilities import EndpointCapabilities
from spiritscout.gateway.context import DecisionMemory
from spiritscout.gateway.costs import configured_usd
from spiritscout.gateway.litellm_runtime import load_litellm
from spiritscout.gateway.pricing import estimate_deepseek_cny
from spiritscout.gateway.registry import ModelRegistry
from spiritscout.gateway.retry import recoverable, retry_delay, status_code
from spiritscout.gateway.session_model import Selector, model_entries_source, selection
from spiritscout.tools.invocation import ExecutionScope, current_execution_scope


@dataclass
class ChatResponse:
    content: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    cost_usd: float
    latency_ms: float
    fallback_used: bool = False
    reasoning: str = ""          # 推理模型思考内容（reasoning_content/thinking）
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    finish_reason: str = ""
    cached_input_tokens: int | None = None
    cache_write_tokens: int | None = None
    first_delta_ms: float | None = None
    call_id: str = ""
    public_streamed: bool = False


def output_lost(resp: ChatResponse) -> bool:
    """检查模型正文是否为空或因输出上限截断，供决策重试使用。"""
    return (not str(resp.content or "").strip()) or getattr(resp, "finish_reason", "") in ("length", "max_tokens")


async def chat_decision(
    gateway: ModelGateway,
    messages: list[dict[str, Any]],
    *,
    audit=None,
    actor: str = "",
    memory: DecisionMemory | None = None,
    local_tool_handler: Callable[[Any, Any], Awaitable[dict[str, Any] | None]] | None = None,
    **kwargs: Any,
) -> ChatResponse:
    """主 Agent 与 JSON 子 Agent 共用按需技能通道；不额外调用路由模型。"""
    from spiritscout.blackboard.exchange import (
        GUIDANCE,
        NAMES,
        SCHEMAS,
        execute,
        memory_contract,
        project_rules,
    )
    from spiritscout.resources.runtime import (
        SKILL_GUIDANCE,
        SKILL_NAMES,
        SKILL_SCHEMAS,
        SkillRuntime,
    )
    from spiritscout.traffic.tools import NAMES as TRAFFIC_NAMES

    runtime = getattr(gateway, "skill_runtime", None)
    runtime = runtime if isinstance(runtime, SkillRuntime) else None
    bb = getattr(memory, "blackboard", None)
    if (runtime is None and bb is None) or kwargs.get("response_format") != "json":
        return await _chat_decision_once(gateway, messages, audit=audit, actor=actor,
                                         memory=memory, **kwargs)
    memory = memory if memory is not None else DecisionMemory()
    shared_memory = (getattr(memory, 'shared_memory_enabled', False)
                     and not getattr(getattr(gateway, 'config', None), 'lightweight_local', False))
    original = copy.deepcopy(messages)
    schemas = (SKILL_SCHEMAS if runtime else []) + (SCHEMAS if bb is not None else [])
    from spiritscout.competition import catalog

    catalog_schemas = catalog.schemas(bb)
    schemas += catalog_schemas
    catalog_names = catalog.NAMES if catalog_schemas else set()
    if memory.history_lookup is not None:
        from spiritscout.tools.history import SCHEMA as HISTORY_SCHEMA

        schemas.append(HISTORY_SCHEMA)
    if getattr(memory.agent_type, "value", "") == "report":
        schemas = [schema for schema in schemas if schema["function"]["name"] not in {"blackboard_write", "exploration_write", "asset_link"}]
    legacy_systems = []
    for message in original:
        if message.get("role") == "system":
            guidance = [text for enabled, text in ((runtime is not None, SKILL_GUIDANCE), (bb is not None, GUIDANCE))
                        if enabled]
            contract = ('\n需要读取资料或共享事实时，只返回 {"skill_requests":[{"name":"工具名",'
                '"arguments":{}}]}；结果回灌后继续原 JSON 任务。统一工具契约：'
                + json.dumps(schemas, ensure_ascii=False, separators=(",", ":")))
            legacy_systems.append((message, message['content'] + '\n' + ''.join(guidance) + contract))
            missing = ''.join(text for text in guidance if text not in message['content'])
            message['content'] += ('\n' + missing if missing else '') + contract
        elif message.get("role") == "user" and bb is not None:
            message["content"] = json.dumps(project_rules(bb, json.loads(message["content"])), ensure_ascii=False)
    if memory.messages and '\n'.join(text for _, text in legacy_systems) == memory.system:
        # 已提交检查点的契约保持逐字不变；新阶段才使用去重后的短契约。
        for message, text in legacy_systems:
            message['content'] = text
    observations: list[dict[str, Any]] = []
    while True:
        if runtime is not None and runtime.pause_gate is not None:
            await runtime.pause_gate.wait()
        prepared = copy.deepcopy(original)
        payload = {"skill_context": memory.skills.get("context", {})}
        if shared_memory:
            # 扩展契约作为增量现场字段，不替换已缓存的 system 工具契约。
            payload['shared_memory_contract'] = memory_contract(
                readonly=getattr(memory.agent_type, 'value', '') in ('report', 'verifier'))
        if runtime:
            payload["available_skills"] = runtime.discovery()
        if observations:
            payload["skill_observations"] = observations
        prepared.append({"role": "user", "content": json.dumps(payload, ensure_ascii=False)})
        response = await _chat_decision_once(gateway, prepared, audit=audit, actor=actor,
                                             memory=memory, **kwargs)
        try:
            data = extract_json(response.content)
        except ValueError:
            data = None
        requests = data.get("skill_requests") if isinstance(data, dict) else None
        if not isinstance(requests, list) or not requests:
            return response
        for request in requests:
            name = request.get("name", "") if isinstance(request, dict) else ""
            arguments = request.get("arguments", {}) if isinstance(request, dict) else {}
            scope = current_execution_scope.get() or ExecutionScope()
            call_id = uuid.uuid4().hex
            detail = {"task_id": scope.task_id, "route_id": scope.route_id}
            if audit is not None:
                audit.log("agent.tool_call", actor, {**detail, "calls": [
                    {"id": call_id, "name": name if isinstance(name, str) and name in SKILL_NAMES | NAMES | TRAFFIC_NAMES | catalog_names else "resource_request", "arguments": arguments}]})
            local_result = None
            if local_tool_handler is not None:
                token = current_execution_scope.set(replace(scope, agent_id=actor,
                    tool_call_id=call_id, tool_name=name))
                try:
                    local_result = await local_tool_handler(name, arguments)
                finally:
                    current_execution_scope.reset(token)
            if name == "history_lookup" and memory.history_lookup is not None and local_result is None:
                if not isinstance(arguments, dict):
                    local_result = {"ok": False, "error": "history_lookup 参数必须是对象"}
                else:
                    token = current_execution_scope.set(replace(scope, agent_id=actor,
                        tool_call_id=call_id, tool_name=name))
                    try:
                        local_result = await memory.history_lookup(arguments)
                    finally:
                        current_execution_scope.reset(token)
            if local_result is not None:
                result = local_result
                observations.append({"name": name, **result})
            elif isinstance(name, str) and name in catalog_names:
                result = catalog.execute(bb, arguments, actor=actor, agent_type=memory.agent_type)
                observations.append({"name": name, **result})
            elif isinstance(name, str) and name in NAMES:
                token = current_execution_scope.set(replace(scope, agent_id=actor,
                    step_id=scope.step_id or memory.checkpoint_key, tool_call_id=call_id, tool_name=name))
                try:
                    result = execute(bb, name, arguments, actor=actor,
                                     agent_type=memory.agent_type, source=detail, memory_enabled=shared_memory)
                finally:
                    current_execution_scope.reset(token)
                observations.append({"name": name, **result})
            else:
                result = (runtime.execute(name, arguments, memory.skills,
                                          seen=set(memory.skills.get("context", {})))
                          if runtime else {"ok": False, "error": "未装配技能工具"})
                if result.get("content") is not None and result.get("ok"):
                    memory.skills.setdefault("context", {})[result["ref"]] = result
                observations.append({"name": name, **{k:v for k,v in result.items() if k != "content"}})
            brief = {k: v for k, v in result.items() if k != "content"}
            if audit is not None:
                audit.log("agent.tool_result", actor, {**detail, "id": call_id, "name": name,
                    "ok": result["ok"], "note": result.get("note", ""),
                    "result": json.dumps(brief, ensure_ascii=False), "skill": brief})
                if isinstance(name, str) and name in SKILL_NAMES and result.get("ok") and "content" in result:
                    audit.log("skill.loaded" if name == "skill_open" else "skill.file_read", actor,
                              {**detail, **brief})
        memory.persist()


async def _chat_decision_once(
    gateway: ModelGateway, messages: list[dict[str, Any]], *, audit=None,
    actor: str = "", memory: DecisionMemory | None = None, **kwargs: Any,
) -> ChatResponse:
    """决策 JSON 通道：输出为空或被端点截断时加大输出余量重试一次。

    思考型模型可能把输出额度耗在思考上，正文为空或只剩半截 JSON——解析
    失败会被上层当成决策缺席走规则回退，一次重试远比误判便宜。重试失败
    沿用原响应交由上层解析兜底，不掩盖原始结果。"""
    if not getattr(getattr(gateway, 'config', None), 'lightweight_local', False):
        from spiritscout.gateway.context import (
            EVIDENCE_REUSE_GUIDANCE,
            EXECUTION_DATA_GUIDANCE,
            FAILURE_ATTRIBUTION_GUIDANCE,
        )

        # 约束随 snapshot 首次发送，已有检查点只追加 add 补丁；不改 system/旧前缀。
        messages = [*messages, {'role': 'user', 'content': json.dumps(
            {'execution_data_rules': EXECUTION_DATA_GUIDANCE,
             'failure_attribution_rules': FAILURE_ATTRIBUTION_GUIDANCE,
             'evidence_reuse_rules': EVIDENCE_REUSE_GUIDANCE}, ensure_ascii=False)}]
    if memory is not None:
        budget_for = getattr(gateway, "context_budget", None)
        budget = budget_for(**kwargs) if callable(budget_for) else None
        messages = memory.prepare(messages, max_input_tokens=budget,
            compact_patches=bool(getattr(getattr(gateway, "config", None), "compact_decision_patches", False)),
            stable_snapshot_prefix=bool(getattr(getattr(gateway, "config", None), "stable_snapshot_prefix", False)))
        # 追加式现场已由 DecisionMemory 管理；二次节选历史会改写缓存前缀。
        kwargs["preserve_context"] = True
        if audit is not None and memory.segment_changed:
            audit.log("context.decision_segment", actor, memory.segment_info)
        if memory.pending_compaction:
            from spiritscout.gateway.manual_context import record_result

            record_result(memory.blackboard, memory.pending_compaction,
                f"decision:{memory.checkpoint_key or actor}",
                memory.segment_info["estimated_tokens_before"], memory.segment_info["estimated_tokens_after"],
                audit=audit, actor=actor)
    async def chat(options: dict[str, Any]) -> ChatResponse:
        # 主控决策不一定处于工具执行上下文；身份仍须传到网关才能启用
        # 角色流式输出，并保留已有任务、路由和身份边界。
        scope = current_execution_scope.get() or ExecutionScope()
        token = current_execution_scope.set(replace(scope, agent_id=actor or scope.agent_id))
        try:
            return await gateway.chat(messages, **options)
        finally:
            current_execution_scope.reset(token)

    resp = await chat(kwargs)
    if output_lost(resp):
        if audit is not None:
            audit.log("llm.output_retry", actor, {
                "task_type": kwargs.get("task_type", ""),
                "finish_reason": resp.finish_reason,
                "content_chars": len(resp.content or "")})
        try:
            retry_kwargs = {**kwargs, "max_tokens": max(32768, (kwargs.get("max_tokens") or 0) * 2)}
            retried = await chat(retry_kwargs)
            if not output_lost(retried):
                resp = retried
        except Exception:  # noqa: BLE001, S110 —— 重试失败沿用原响应，解析端兜底
            pass
    parsed: Any = None
    if (kwargs.get("response_format") == "json" or memory is not None) and not output_lost(resp):
        # 决策 JSON 缺席即质量事件：上层会当决策缺席走规则回退，此处留痕
        # 让每次降级可观测（extract_json 未命中抛错，回退策略仍由调用方决定）
        try:
            parsed = extract_json(resp.content)
        except ValueError:
            parsed = None
        if not isinstance(parsed, dict):
            # 正文完整却不成 JSON（散文式回答）偶有发生，原样重试一次常可
            # 恢复；重试失败沿用原响应，解析兜底交给调用方。
            try:
                retried = await chat(kwargs)
                try:
                    candidate = extract_json(retried.content)
                except ValueError:
                    candidate = None
                if isinstance(candidate, dict):
                    resp, parsed = retried, candidate
            except Exception:  # noqa: BLE001, S110 —— 重试失败沿用原响应，解析端兜底
                pass
            if audit is not None and not isinstance(parsed, dict):
                audit.log("llm.json_miss", actor, {
                    "task_type": kwargs.get("task_type", ""),
                    "finish_reason": resp.finish_reason,
                    "preview": (resp.content or "")[:200]})
    if memory is not None and not output_lost(resp) and isinstance(parsed, dict):
        memory.commit(resp.content or "", reasoning=getattr(resp, "reasoning", "") or "")
    from spiritscout.gateway.progress import publish_progress

    publish_progress(audit, actor, resp.content or "", call_id=getattr(resp, 'call_id', ''),
                     streamed=getattr(resp, 'public_streamed', False))
    return resp


@dataclass
class BudgetTracker:
    """用量计量（token/美元/按模型/按模式）。

    只计量不拦截：进度性的杀开关（预算耗尽/模式熔断）已移除——调查正酣时
    被后端规则掐断对用户是灾难；用量数据仅供控制台展示与成本复盘。
    """

    budget_tokens: int
    budget_usd: float
    mode_budgets: dict[str, int] = field(default_factory=dict)
    used_tokens: int = 0
    used_usd: float = 0.0
    per_model_tokens: dict[str, int] = field(default_factory=dict)
    per_mode_tokens: dict[str, int] = field(default_factory=dict)
    mode: str = ""
    call_log: list[dict] = field(default_factory=list)
    # 记账钩子：每笔调用后把用量快照外发（控制台实时展示，不等终场汇总）
    on_record: Any = None
    on_call: Any = None

    def record(self, model: str, tokens: int, usd: float, ts: float = 0, **metrics: Any) -> None:
        self.used_tokens += tokens
        self.used_usd += usd
        self.per_model_tokens[model] = self.per_model_tokens.get(model, 0) + tokens
        if self.mode:
            self.per_mode_tokens[self.mode] = self.per_mode_tokens.get(self.mode, 0) + tokens
        import time as _t
        entry = {
            "ts": ts or _t.time(), "model": model,
            "tokens": tokens, "cost_usd": usd, "mode": self.mode,
            "call_id": metrics.pop("call_id", None) or uuid.uuid4().hex, **metrics}
        self.call_log.append(entry)
        if self.on_call is not None:
            self.on_call(entry)
        if self.on_record is not None:
            # 展示面失败不拖累记账主链（sink 自身须可容错，如落盘瞬时失败）
            with contextlib.suppress(Exception):
                self.on_record(self.persist_snapshot())

    def persist_snapshot(self) -> dict:
        """落盘快照：实时计数 + 逐笔时序（进程续传时回灌 BudgetTracker）。"""
        snap = self.live_snapshot()
        snap.pop("live", None)
        snap["call_series"] = self.call_series()
        return snap

    def restore(self, snap: dict) -> None:
        """回灌上一进程的累计用量与逐笔时序（续传不重新从零计起）。"""
        self.used_tokens += int(snap.get("used_tokens", 0) or 0)
        self.used_usd += float(snap.get("used_usd", 0.0) or 0.0)
        for model, tokens in (snap.get("per_model_tokens") or {}).items():
            self.per_model_tokens[model] = self.per_model_tokens.get(model, 0) + int(tokens or 0)
        for mode, tokens in (snap.get("per_mode_tokens") or {}).items():
            self.per_mode_tokens[mode] = self.per_mode_tokens.get(mode, 0) + int(tokens or 0)
        self.call_log.extend(
            e for e in (snap.get("call_series") or []) if isinstance(e, dict))

    def live_snapshot(self) -> dict:
        """轻量实时快照（不含逐笔时序——文件随写随读，保持小体积）。"""
        return {
            "used_tokens": self.used_tokens,
            "used_usd": round(self.used_usd, 6),
            "per_model_tokens": dict(self.per_model_tokens),
            "per_mode_tokens": dict(self.per_mode_tokens),
            "mode": self.mode,
            "calls": len(self.call_log),
            "cache": self.cache_snapshot(),
            "live": True,
        }

    def cache_snapshot(self) -> dict[str, Any]:
        return cache_summary(self.call_log)

    def call_series(self) -> list[dict]:
        """逐笔调用记录（时序图表数据源）。"""
        return list(self.call_log)


class ModelGateway:
    def __init__(
        self,
        registry: ModelRegistry,
        config: GatewayConfig | None = None,
        audit: AuditLogger | None = None,
        mock_backend: MockBackend | None = None,
        pause_gate: PauseGate | None = None,
    ):
        self.prefix_tracker = PrefixTracker()
        self.registry = registry
        self.config = config or GatewayConfig()
        self.endpoint_capabilities = EndpointCapabilities(enabled=self.config.remember_endpoint_capabilities)
        self.audit = audit or NullAuditLogger()
        self.budget = BudgetTracker(
            self.config.budget_tokens, self.config.budget_usd,
            mode_budgets=dict(self.config.mode_budget_tokens),
        )
        self._mock = mock_backend or MockBackend()
        self._rate_state: dict[str, list[float]] = {}
        self.skill_runtime: Any = None
        self.pause_gate = pause_gate
        self._session_model: Selector = selection()
        self._missing_selection = ""
        self._entries_source = model_entries_source()
        self._entries_version: list | None = None
        from spiritscout.gateway.official_prices import price_catalog
        self.pricing = price_catalog()

    def _refresh_selection_registry(self) -> None:
        entries = self._entries_source() if self._entries_source else None
        if entries and entries is not self._entries_version:
            self.registry = ModelRegistry(entries)
            self._entries_version = entries

    def set_session_model(self, selector: Selector) -> None:
        self._session_model = selector
        self._missing_selection = ""

    def selected_model(self) -> str:
        self._refresh_selection_registry()
        selector = self._session_model
        ref = str(selector() if callable(selector) else selector).strip()
        if not ref:
            return ""
        if self.registry.has(ref):
            self._missing_selection = ""
            return self.registry.get(ref).key
        if ref != self._missing_selection:
            self.audit.log("model.override_missing", "gateway", {"model": ref})
            self._missing_selection = ref
        return ""

    def resolve_model(self, *, model: str | None = None, task_type: str = "execution",
                      required_capability: str | None = None) -> ModelEntry:
        self._refresh_selection_registry()
        return self.registry.route(task_type, prefer_model=model or self.selected_model(),
                                   required_capability=required_capability)

    def set_mode(self, mode: str) -> None:
        """设置当前运行模式（src/ctf/competition）：按模式分开计量用量。"""
        self.budget.mode = mode

    # ------------------------------------------------------------ 主入口

    async def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        task_type: str = "execution",
        model: str | None = None,
        required_capability: str | None = None,
        temperature: float = 0.2,
        max_tokens: int | None = None,
        response_format: str | None = None,
        timeout_seconds: int | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        on_delta: DeltaCallback | None = None,
        reasoning_effort: str = "",
        preserve_context: bool = False,
        preserve_tool_order: bool = False,
    ) -> ChatResponse:
        """统一对话入口：路由 → 限流 → 调用（主备切换）→ 计量 → 审计。

        timeout_seconds：每个候选模型的硬超时，包含重试和退避；缺省用网关配置。重推理角色
        （如解题环）可放宽，避免长链推理被全局默认值中途掐死。
        tools/on_delta：原生工具调用与流式增量（主备切换时若已吐出增量，
        切换前投递 reset 让消费端清屏，避免两次尝试的文本叠加）。
        reasoning_effort：思考强度取值，按候选模型各自声明的档位把关
        （未声明的取值不下发，见 _resolve_effort）。
        max_tokens：单次输出上限。None（默认）= 不设硬顶——是否限、限多少
        由模型档案声明（ModelEntry.max_output_tokens）或端点自定；上限只影响
        生成在哪停，设小了思考型模型会把额度耗在思考上、正文被截成半截。
        小通道（路由/连通性探测）可传定值收紧。"""
        broker = getattr(self, "questions", None)
        scope = current_execution_scope.get()
        if broker is not None and scope is not None:
            await broker.wait_for_task(scope.task_id)
        entry = self.resolve_model(
            task_type=task_type, model=model,
            required_capability=required_capability,
        )
        chain = [entry, *self.registry.fallback_of(entry.key)]

        # 流式增量与主备切换的衔接：已吐出的增量在切换前用 reset 清屏
        emitted = False

        async def _relay(kind: str, text: str) -> None:
            nonlocal emitted
            emitted = True
            await emit_delta(on_delta, kind, text)

        last_exc: Exception | None = None
        for idx, candidate in enumerate(chain):
            try:
                await self._rate_limit(candidate)
                if idx > 0 and emitted:
                    await emit_delta(on_delta, "reset", "")
                    emitted = False
                resp = await self._invoke(
                    candidate, messages,
                    temperature=temperature, max_tokens=max_tokens,
                    response_format=response_format,
                    timeout_seconds=timeout_seconds,
                    tools=tools, tool_choice=tool_choice,
                    on_delta=_relay if on_delta is not None else None,
                    # 思考强度按每个候选模型各自声明的档位把关（主备档位可能不同）
                    reasoning_effort=self._resolve_effort(candidate, reasoning_effort),
                    requested_reasoning_effort=reasoning_effort,
                    task_type=task_type,
                    preserve_context=preserve_context, preserve_tool_order=preserve_tool_order,
                )
                if idx > 0:
                    resp.fallback_used = True
                    self.audit.log(
                        "model.fallback", "gateway",
                        {"from": entry.model, "to": candidate.model, "reason": str(last_exc)},
                    )
                return resp
            except Exception as exc:  # noqa: BLE001 —— 主备切换语义（4.9.3-5）
                last_exc = exc
                continue
        raise SpiritScoutError(f"模型调用全链失败（主备均不可用）: {last_exc}")

    def context_budget(self, *, task_type: str = "execution", model: str | None = None,
                       required_capability: str | None = None,
                       max_tokens: int | None = None, **kwargs: Any) -> int | None:
        """和 chat 使用同一路由，向对话所有者暴露输入整理阈值。"""
        from spiritscout.gateway.context import input_window_budget

        entry = self.resolve_model(task_type=task_type, model=model,
                                   required_capability=required_capability)
        return input_window_budget(entry.context_window, max_tokens or entry.max_output_tokens)

    # ------------------------------------------------------------ 内部

    def context_identity(self, *, model: str | None = None, task_type: str = "execution") -> dict[str, str]:
        """对话协议身份；不包含密钥，供显式接力核对模型与端点。"""
        entry = self.resolve_model(task_type=task_type, model=model)
        return {"model": entry.model, "provider": entry.provider,
                "base_url": entry.base_url, "api_format": entry.api_format,
                **({"model_key": entry.key, "provider_ref": entry.provider_ref} if entry.provider_ref else {})}

    def _resolve_effort(self, entry: ModelEntry, requested: str) -> str:
        """思考强度把关：只下发该模型自己声明过的取值。

        各模型支持的思考强度并不一致（有的 low/medium/high，有的另有 ultra），
        所以档位由每个模型条目自行声明，后端不设固定候选；请求值不在声明内
        时不下发并留痕（不猜、不代填、不静默改档）。
        """
        want = (requested or "").strip()
        if not want:
            return ""
        if want in entry.reasoning_effort_levels:
            return want
        self.audit.log("model.effort_ignored", "gateway", {
            "model": entry.model, "requested": want,
            "declared": list(entry.reasoning_effort_levels),
            "reason": ("该模型未声明此思考强度取值" if entry.reasoning_effort_levels
                       else "该模型未声明思考强度"),
        })
        return ""

    async def _invoke(
        self,
        entry: ModelEntry,
        messages: list[dict[str, Any]],
        *,
        temperature: float,
        max_tokens: int | None,
        response_format: str | None,
        timeout_seconds: int | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        on_delta: DeltaCallback | None = None,
        reasoning_effort: str = "",
        requested_reasoning_effort: str = "",
        task_type: str = "execution",
        preserve_context: bool = False,
        preserve_tool_order: bool = False,
    ) -> ChatResponse:
        if entry.auth_method == 'kimi_oauth':
            from spiritscout.web.provider_auth import access_token
            entry = entry.model_copy(update={'api_key': await access_token(entry)})
        backend: ChatBackend = backend_for(entry, self._mock, capabilities=self.endpoint_capabilities)
        messages = copy.deepcopy(messages)
        if entry.context_window and not preserve_context:
            from spiritscout.gateway.context import (
                compact_history_tokens,
                input_window_budget,
            )

            budget = input_window_budget(entry.context_window, max_tokens or entry.max_output_tokens)
            if budget is not None:
                compact_history_tokens(messages, budget, tools=tools)
        if tools:
            tools = copy.deepcopy(tools)
            if not preserve_tool_order:
                tools = sorted(tools, key=lambda t: str(t.get("function", {}).get("name", t.get("name", ""))))
                tools = json.loads(json.dumps(tools, ensure_ascii=False, sort_keys=True))
            # 保留工具契约时也保留字段顺序。约束解码端点会按 properties 顺序生成参数；
            # 将 search/replace 排成 replace/search 会让小模型先生成新文、再选择要替换的原文。
        # 输出上限落点：调用点显式给定值优先（小通道定值）；否则按模型档案
        # 声明下发；档案也没声明就 None（请求不带该字段，端点自定）
        if max_tokens is None and entry.max_output_tokens > 0:
            max_tokens = entry.max_output_tokens
        from spiritscout.gateway.billing import quote_for

        pricing_snapshot = await quote_for(entry, self.pricing)
        started = time.perf_counter()
        wall = time.time()                      # 记账用墙钟（时序图按日聚合）
        scope = current_execution_scope.get() or ExecutionScope()
        actor = scope.agent_id or "gateway"
        role = next((line[6:].strip() for m in messages if m.get("role") == "system"
                     for line in str(m.get("content") or "").splitlines() if line.startswith("ROLE: ")), "")
        prefix = self.prefix_tracker.observe(
            (entry.key, entry.provider, entry.base_url or "", entry.model, actor, scope.task_id or "", scope.route_id or "", task_type, role),
            messages, tools,
            conversation_key=(actor, scope.task_id or '', scope.route_id or '', task_type),
            model_identity=(entry.key, entry.provider, entry.base_url or '', entry.model),
            request_options={'api_format': entry.api_format, 'reasoning_effort': reasoning_effort,
                'temperature': temperature, 'max_tokens': max_tokens, 'tool_choice': tool_choice,
                'response_format': response_format, 'prompt_caching': entry.prompt_caching})
        call = {"call_id": f"model-{uuid.uuid4().hex}", "model": entry.model, "model_key": entry.key, "provider_ref": entry.provider_ref, "runtime_version": __version__,
                "runtime_manifest_id": getattr(self, "runtime_manifest_id", ""),
                "pricing_snapshot": pricing_snapshot,
                "api_format": entry.api_format, "configured_context_window": entry.context_window,
                "requested_reasoning_effort": requested_reasoning_effort,
                "sent_reasoning_effort": reasoning_effort,
                "response_format": response_format or "",
                "task_type": task_type, "task_id": scope.task_id, "route_id": scope.route_id, "cache_scope": role or task_type, **prefix}
        self.audit.log("model.started", actor, call)
        stream = None
        if on_delta is None and scope.agent_id:
            from spiritscout.gateway.streaming import AuditStream

            stream = AuditStream(self.audit, actor, call)
            on_delta = stream
        from spiritscout.gateway.streaming import ModelWait

        waiting = ModelWait(self.audit, actor, call) if on_delta is None else None
        attempts = AttemptTrace(self.audit, actor, call)
        attempt_token = current_attempt_trace.set(attempts)
        timeout = timeout_seconds or self.config.request_timeout_seconds
        deadline = asyncio.timeout(None)
        retry_index = 0
        emitted_attempt = False
        deliver = on_delta

        def relay(kind: str, text: str) -> Any:
            nonlocal emitted_attempt
            if text and kind in {"reasoning", "text", "tool_call"}:
                deadline.reschedule(asyncio.get_running_loop().time() + timeout)
            if kind == "reset":
                emitted_attempt = False
            elif text:
                emitted_attempt = True
            return deliver(kind, text) if deliver is not None else None

        try:
            if isinstance(backend, LiteLLMBackend):
                # 启动预热尚未完成时，等待本地 SDK 不消耗远端输出的超时窗口。
                await load_litellm()
            deadline = asyncio.timeout(timeout)
            backend_options = ({"_lightweight_local": self.config.lightweight_local}
                               if entry.provider == "ollama" else {})
            # 首次输出和后续增量共用空闲窗口；只有实际内容能延长等待。
            # 重试退避和本地等待提示不会刷新计时。
            async with deadline:
                while True:
                    try:
                        raw = await backend.complete(
                            entry, messages,
                            temperature=temperature, max_tokens=max_tokens,
                            timeout=timeout,
                            response_format=response_format,
                            tools=tools, tool_choice=tool_choice,
                            on_delta=relay if deliver is not None else None,
                            reasoning_effort=reasoning_effort, **backend_options,
                        )
                        break
                    except Exception as exc:
                        if (not recoverable(exc) or self.config.max_retries is not None
                                and retry_index >= self.config.max_retries):
                            raise
                        attempts.finish("failed")
                        delay = retry_delay(exc, retry_index, self.config)
                        retry_index += 1
                        self.audit.log("model.retry_scheduled", actor, {
                            **call, "retry_index": retry_index, "delay_seconds": delay,
                            "retry_at": time.time() + delay, "status_code": status_code(exc),
                            "error": str(exc)[:300]})
                        if emitted_attempt:
                            await emit_delta(relay, "reset", "")
                        await asyncio.sleep(delay)
                        await self._rate_limit(entry)
                        if self.pause_gate is not None:
                            await self.pause_gate.wait()
                        self.audit.log("model.retrying", actor, {**call, "retry_index": retry_index})
        except BaseException as exc:
            expired = isinstance(exc, TimeoutError) and deadline.expired()
            error = f"模型连续超过 {timeout} 秒没有新输出，已取消本次请求" if expired else str(exc)
            attempts.finish("cancelled" if isinstance(exc, asyncio.CancelledError) else "failed")
            self._record_usage(entry, attempts.accounted_usage(), attempts, call, actor, wall,
                               "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed")
            if stream is not None:
                stream.flush()
            self.audit.log("model.cancelled" if isinstance(exc, asyncio.CancelledError)
                           else "model.failed", actor,
                           {**call, "error": error[:300],
                            "latency_ms": round((time.perf_counter() - started) * 1000, 1)})
            if expired:
                raise TimeoutError(error) from exc
            raise
        finally:
            if waiting is not None:
                waiting.close()
            current_attempt_trace.reset(attempt_token)
        if stream is not None:
            # 不支持流式的端点至少回放实际返回正文，不能伪造生成中的分析。
            if not stream.emitted and not stream.parts:
                stream("reasoning", raw.get("reasoning", ""))
                stream("text", raw.get("content", ""))
            stream.flush()
        latency = (time.perf_counter() - started) * 1000
        accounted = attempts.accounted_usage(raw)
        metrics, total_tokens, cost = self._record_usage(entry, {**raw, **accounted}, attempts, call, actor, wall, "completed")
        self.audit.log(
            "model.call", actor,
            {**call, "tokens": total_tokens,
             "input_tokens": accounted.get("prompt_tokens", raw["prompt_tokens"]),
             "output_tokens": accounted.get("completion_tokens", raw["completion_tokens"]),
             "cost_usd": round(cost, 6), "latency_ms": round(latency, 1),
             "effort": reasoning_effort, **metrics,
             "tool_calls": [c.get("name") for c in raw.get("tool_calls", [])]},
        )
        return ChatResponse(
            call_id=call['call_id'], public_streamed=bool(stream and stream.public_sent),
            cached_input_tokens=raw.get("cached_input_tokens"),
            cache_write_tokens=raw.get("cache_write_tokens"),
            first_delta_ms=raw.get("first_delta_ms"),
            content=raw["content"],
            model=entry.model,
            prompt_tokens=raw["prompt_tokens"],
            completion_tokens=raw["completion_tokens"],
            cost_usd=cost,
            latency_ms=latency,
            reasoning=str(raw.get("reasoning", "") or ""),
            tool_calls=list(raw.get("tool_calls", []) or []),
            finish_reason=str(raw.get("finish_reason", "") or ""),
        )

    def _record_usage(self, entry: ModelEntry, raw: dict[str, Any], attempts: AttemptTrace,
                      call: dict[str, Any], actor: str, wall: float, status: str) -> tuple[dict[str, Any], int, float]:
        """一次逻辑调用入账一次，含已报告的重试、失败和取消用量。"""
        metrics = {key: raw.get(key) for key in ("cached_input_tokens", "cache_write_tokens", "first_delta_ms")}
        metrics.update(runtime_version=__version__, runtime_manifest_id=getattr(self, "runtime_manifest_id", ""), usage_status=raw.get("usage_status", "unknown"),
                       call_status=status, **attempts.metrics())
        metrics.update(configured_usd(entry, raw))
        metrics.update({key: call[key] for key in (
            "model_key", "provider_ref", "api_format", "configured_context_window",
            "requested_reasoning_effort", "sent_reasoning_effort")})
        metrics.update({key: raw[key] for key in ('queue_duration_ms', 'load_duration_ms',
                        'prompt_eval_duration_ms', 'eval_duration_ms', 'eval_tokens_per_second') if key in raw})
        metrics["patch_optimization_enabled"] = self.config.compact_decision_patches
        if entry.billing_scheme == 'manual':
            metrics.update(estimate_deepseek_cny(entry, wall, raw["prompt_tokens"],
                                                 raw.get("cached_input_tokens"), raw["completion_tokens"]))
        else:
            from spiritscout.gateway.billing import estimate
            metrics.update(estimate(entry, call['pricing_snapshot'], wall, raw))
        metrics.update({key: call[key] for key in ("cache_scope", "task_id", "route_id")})
        metrics.update(input_tokens=raw["prompt_tokens"], output_tokens=raw["completion_tokens"],
                       task_type=call["task_type"], actor=actor, call_id=call["call_id"])
        metrics.update({key: call[key] for key in ("request_bytes", "reused_prefix_bytes", "new_suffix_bytes", "context_parts", "cache_diagnostics")})
        total_tokens = raw["prompt_tokens"] + raw["completion_tokens"]
        cost = (
            raw["prompt_tokens"] / 1e6 * entry.cost_input_per_mtok
            + raw["completion_tokens"] / 1e6 * entry.cost_output_per_mtok
        )
        read = raw.get("cached_input_tokens")
        write = raw.get("cache_write_tokens")
        if read is not None and entry.cost_cached_input_per_mtok is not None:
            cost += min(read, raw["prompt_tokens"]) / 1e6 * (entry.cost_cached_input_per_mtok - entry.cost_input_per_mtok)
        if write is not None and entry.cost_cache_write_per_mtok is not None:
            cost += min(write, max(0, raw["prompt_tokens"] - (read or 0))) / 1e6 * (entry.cost_cache_write_per_mtok - entry.cost_input_per_mtok)
        if entry.billing_scheme != 'manual':
            cost = 0.0  # 旧 USD 累加器不能混入人民币参考价或订阅费；新费用视图使用覆盖率。
        self.budget.record(entry.key, total_tokens, cost, ts=wall, **metrics)
        return metrics, total_tokens, cost

    async def _rate_limit(self, entry: ModelEntry) -> None:
        """按模型 RPM 限流（注册表 rate_limit_rpm）。"""
        rpm = max(entry.rate_limit_rpm, 1)
        window = self._rate_state.setdefault(entry.key, [])
        now = time.monotonic()
        while True:
            window[:] = [t for t in window if now - t < 60.0]
            if len(window) < rpm:
                window.append(now)
                return
            await asyncio.sleep(max(60.0 - (now - window[0]), 0.05))
            now = time.monotonic()

    # ------------------------------------------------------------ 状态

    def usage_report(self) -> dict:
        return {
            "used_tokens": self.budget.used_tokens,
            "used_usd": round(self.budget.used_usd, 6),
            "per_model_tokens": dict(self.budget.per_model_tokens),
            "per_mode_tokens": dict(self.budget.per_mode_tokens),
            "mode": self.budget.mode,
            "call_series": self.budget.call_series(),
            "cache": self.budget.cache_snapshot(),
        }


class AgentBoundGateway:
    """按 Agent 绑定模型的网关包装（Web 编队页分配）。

    chat 未显式给 model 时优先采用会话统一选择，再采用该 Agent 被指派的模型；模型为空 = 不干预
    （维持档位路由现状）。其余属性（budget/usage_report/...）全部透传内层网关，
    预算计量、限流、主备切换、降级语义不变——本包装只改「谁来答」，不改治理。
    """

    def __init__(self, inner: ModelGateway, model: str = "", *,
                 prefer_session: bool = False) -> None:
        self._inner = inner
        self._model = model
        self._prefer_session = prefer_session

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def _bound_kwargs(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        if not kwargs.get("model"):
            selected = self._inner.selected_model()
            if selected or self._model:
                kwargs["model"] = selected or self._model
        return kwargs

    def resolve_model(self, **kwargs: Any) -> ModelEntry:
        return self._inner.resolve_model(**self._bound_kwargs(kwargs))

    async def chat(self, messages: list[dict[str, str]], **kwargs: Any) -> ChatResponse:
        return await self._inner.chat(messages, **self._bound_kwargs(kwargs))

    def context_budget(self, **kwargs: Any) -> int | None:
        """容量查询也必须遵从编队绑定，不能错用注册表第一个模型。"""
        budget_for = getattr(self._inner, "context_budget", None)
        return budget_for(**self._bound_kwargs(kwargs)) if callable(budget_for) else None

    def context_identity(self, **kwargs: Any) -> dict[str, str]:
        return self._inner.context_identity(**self._bound_kwargs(kwargs))
