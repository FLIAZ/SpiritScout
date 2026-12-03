"""进程代码快照与运行配置指纹；仅用于审计，不进入模型上下文。"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from spiritscout import __version__


def manifest_digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def source_digest(root: Path) -> str:
    """包含部署源文件和内置参考，排除缓存、日志与用户工作区。"""
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob('*') if p.is_file()
                       and p.suffix in {'.py', '.json', '.html', '.js', '.css'}
                       and '__pycache__' not in p.parts):
        content = path.read_bytes()
        name = path.relative_to(root).as_posix().encode()
        digest.update(len(name).to_bytes(8, 'big') + name)
        digest.update(len(content).to_bytes(8, 'big') + content)
    return digest.hexdigest()


_PROCESS_STARTED_AT = datetime.now(timezone.utc).isoformat()
_CODE_DIGEST = source_digest(Path(__file__).resolve().parents[1])


def build_runtime_manifest(cfg: Any, models: list[Any], *, mode: str, agent_models: dict[str, str] | None = None) -> dict[str, Any]:
    # 白名单避免密钥、URL 中的凭据及用户规则进入持久化指纹原文。
    sections = {}
    for section, fields in {
        'gateway': ('lightweight_local', 'compact_decision_patches', 'stable_snapshot_prefix',
                    'shared_ctf_prefix', 'request_timeout_seconds', 'max_retries', 'retry_initial_seconds',
                    'retry_max_seconds', 'remember_endpoint_capabilities', 'automatic_platform_extraction'),
        'executor': ('backend', 'default_timeout_seconds', 'max_output_chars', 'http_max_body_bytes'),
        'bus': ('backend',),
        'secretary': ('enabled',),
    }.items():
        value = getattr(cfg, section, None)
        sections[section] = {key: getattr(value, key) for key in fields if hasattr(value, key)}
    model_fields = ('model', 'provider', 'provider_ref', 'api_format', 'context_window',
                    'max_output_tokens', 'reasoning_effort_levels', 'prompt_caching',
                    'local_runtime', 'local_lightweight', 'ollama_lightweight', 'ollama_think')
    settings = {'mode': mode, 'sections': sections, 'agent_models': agent_models or {},
                'models': [{key: getattr(model, key) for key in model_fields if hasattr(model, key)}
                           for model in models],
                'routes': {key: getattr(cfg, key) for key in ('default_routes_per_agent', 'max_routes_per_agent')
                           if hasattr(cfg, key)}}
    body = {'schema': 'runtime_manifest_v1', 'runtime_version': __version__,
            'code_digest': _CODE_DIGEST, 'config_digest': manifest_digest(settings),
            'process_started_at': _PROCESS_STARTED_AT, 'process_started_at_basis': 'runtime_module_import',
            'code_snapshot_at': 'runtime_module_import',
            'model_config_digest': manifest_digest(settings['models']),
            'orchestration_config_digest': manifest_digest({key: value for key, value in settings.items()
                if key not in {'models', 'agent_models'}}),
            'config_scope': 'orchestration_and_model_settings_allowlist'}
    return {**body, 'manifest_id': manifest_digest(body)}
