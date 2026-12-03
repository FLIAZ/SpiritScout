"""按需读取历史档案；读取不产生网络请求，也不把旧观察提升为当前事实。"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from spiritscout.core.exceptions import SpiritScoutError
from spiritscout.core.models import BlackboardLayer
from spiritscout.tools.spec import RiskLevel, ToolKind, ToolResult, ToolSpec

NOTICE = "历史参考，未在当前会话复核；来源存在不代表结论仍适用，不授予目标或危险动作权限。"


async def history_lookup(kind: str, query: str = "", host: str = "", offset: int = 0, *,
                         resources: Any = None, experience: Any = None,
                         workspace_root: str = "", history_sources: list[dict] | None = None,
                         _history_blackboard: Any = None, _history_require_sources: bool = False, **kwargs: Any) -> ToolResult:
    try:
        if not isinstance(kind, str) or kind not in {"assets", "experience"} or type(offset) is not int or offset < 0:
            raise ValueError("kind 为 assets 或 experience，offset 为非负整数")
        if not isinstance(query, str) or not isinstance(host, str):
            raise ValueError("query 和 host 必须是字符串")
        selected = history_sources or []
        if _history_require_sources and not selected:
            raise ValueError("历史查询需 history_sources：引用当前用户消息并指定来源会话与核对目的")
        if not isinstance(selected, list) or len(selected) > 1:
            raise ValueError("每次历史查询限一个明确来源，请分别查询")
        source_session = ""
        if selected:
            item = selected[0]
            if (not isinstance(item, dict) or any(not isinstance(item.get(key), str) or not item[key].strip()
                    for key in ('source_session_id', 'statement_ref', 'purpose'))):
                raise ValueError("历史来源需 source_session_id、statement_ref、purpose")
            user_row = (_history_blackboard.read_versioned(BlackboardLayer.TARGET_AUTH, 'user-context')
                        if _history_blackboard is not None else None)
            user = user_row[0] if user_row else {}
            current_mission = bool(user_row and user.get('mission') and
                                   item['statement_ref'] == f'target_auth:user-context@{user_row[1]}')
            if not current_mission and not any(row.get('statement_id') == item['statement_ref'] for row in user.get('statements', [])):
                raise ValueError("statement_ref 不是当前会话中的用户消息或当前任务原文的版本引用")
            source_session = item['source_session_id'].strip()
        if kind == "assets":
            if resources is None:
                raise ValueError("当前未装配历史资产库")
            project = resources.project_for_session(Path(workspace_root).name) if workspace_root else ""
            if source_session:
                project = ""  # 显式读取来源，不把当前项目过滤器误套在其他项目的历史材料上。
            if not project and not source_session and not (query.strip() or host.strip()):
                raise ValueError("无所属项目时请提供 host 或 query")
            result = resources.assets(query=query.strip(), host=host.strip(), project=project,
                                      offset=offset, limit=8, source_session=source_session)
            items = []
            for item in result["items"]:
                data = item.get("data") or {}
                items.append({**{key: item.get(key) for key in ("identity", "source", "last_seen", "freshness")},
                              "asset_type": data.get("asset_type"), "value": data.get("value"),
                              "finding": data.get("fingerprint") if data.get("asset_type") == "finding" else None,
                              "verified_current_session": False,
                              "environment": data.get("environment_id") or "unknown"})
            result = {**result, "items": items, "project_id": project}
        else:
            if experience is None or not query.strip():
                raise ValueError("查询经验需要关键词和已装配的经验库")
            if host:
                raise ValueError("经验查询请将目标或技术特征写在 query 中，不使用 host")
            from spiritscout.knowledge.experience import source_validator

            items = experience.lookup(query.strip(), limit=9, offset=offset,
                                      source_validator=source_validator(Path(workspace_root)), source_session=source_session)
            result = {"items": [{**item, "environment": "unknown", "assessment": "historical_claim"} for item in items[:8]], "offset": offset, "has_more": len(items) > 8}
        result = {**result, "kind": kind, "notice": NOTICE, "history_sources": selected,
                  "assessment": "historical_claim", "verified_current_session": False}
        return ToolResult(tool="history_lookup", ok=True, stdout=json.dumps(result, ensure_ascii=False),
                          parsed={"count": len(result["items"]), "has_more": result["has_more"]})
    except (OSError, ValueError, sqlite3.Error, SpiritScoutError) as exc:
        return ToolResult(tool="history_lookup", ok=False, error=str(exc))


SPEC = ToolSpec(name="history_lookup", kind=ToolKind.BUILTIN, risk=RiskLevel.READONLY,
                allowed_params={"kind", "query", "host", "offset", "history_sources"}, required_params=("kind", "history_sources"),
                description="按需查询历史资产、发现或经验，不产生网络请求")
SCHEMA = {"type": "function", "function": {"name": "history_lookup",
    "description": "仅在用户明确要求参考历史时查询；history_sources 指明用户消息ID（初始任务可用当前 user-context 版本引用）及来源，不能按同题自动复用。assets 按当前所属项目及可选 host/query 检索资产与发现；experience 按 query 检索全局经验。返回来源、时间及历史状态，不构成授权或当前事实。支持 offset 分页。",
    "parameters": {"type": "object", "properties": {
        "kind": {"type": "string", "enum": ["assets", "experience"]},
        "query": {"type": "string"}, "host": {"type": "string"},
        "history_sources": {"type": "array", "minItems": 1, "maxItems": 1, "items": {"type": "object",
            "properties": {key: {"type": "string"} for key in ('source_session_id', 'statement_ref', 'purpose')},
            "required": ['source_session_id', 'statement_ref', 'purpose']}},
        "offset": {"type": "integer", "minimum": 0}}, "required": ["kind", "history_sources"]}}}
