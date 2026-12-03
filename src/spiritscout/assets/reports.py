"""资产报告边界：兼容明确的字段别名，HTTP 结论由响应证据决定。"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

HTTP_LIVE_STATES = {'http_responded', 'http_verified', 'http_alive', 'http_live', 'live', 'live_verified'}
PROXY_SOURCES = {'session_proxy', 'proxy'}


class CollectedAsset(BaseModel):
    model_config = ConfigDict(extra='forbid')
    value: str = Field(min_length=1)
    asset_type: str = 'domain'
    evidence_ref: str = Field(min_length=1)
    source: str = ''
    ip: str = ''
    cname: str = ''
    title: str = ''
    url: str = ''
    verification_status: str = 'unverified'
    collection_method: str = ''
    related_domain: str = ''
    http_status: int | None = Field(default=None, strict=True, ge=100, le=599)
    response_source: str = ''
    http_error: str = ''
    content_type: str = ''
    server: str = ''
    location: str = ''

    @model_validator(mode='before')
    @classmethod
    def aliases(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        value = dict(value)
        for alias, canonical in (('server_content_type', 'content_type'), ('status_code', 'http_status')):
            if alias in value:
                if canonical in value and value[canonical] != value[alias]:
                    raise ValueError(f'{alias} 与 {canonical} 不一致')
                value[canonical] = value.pop(alias)
        return value

    @field_validator('http_error', mode='before')
    @classmethod
    def error_text(cls, value: Any) -> str:
        if value is None:
            return ''
        if isinstance(value, str):
            return value
        if isinstance(value, list) and all(isinstance(item, str) for item in value):
            return '\n'.join(value)
        raise ValueError('http_error 须为字符串或字符串数组')


def http_attributes(item: CollectedAsset, *, status: Any = None, source: str = '',
                    failure: Any = None, evidence: bool = False) -> dict[str, Any]:
    attrs = item.model_dump(exclude={'value', 'asset_type', 'evidence_ref'})
    attrs['evidence_ref'] = item.evidence_ref
    attrs['http_status'] = None
    if evidence:
        attrs['response_source'] = source
    valid_status = isinstance(status, int) and not isinstance(status, bool) and 200 <= status <= 599
    if evidence and (failure or source in PROXY_SOURCES):
        attrs['verification_status'] = 'verification_failed'
        attrs['http_error'] = (str(failure.get('message') or failure.get('error_type') or 'HTTP 请求失败')
                               if isinstance(failure, dict) else str(failure or '代理未返回目标响应'))
    elif evidence and valid_status and (status != 502 or source == 'target'):
        attrs.update(verification_status='http_responded', http_status=status, http_error='')
    elif item.verification_status in HTTP_LIVE_STATES:
        attrs['verification_status'] = 'unverified'
    if evidence and valid_status and attrs['http_status'] is None:
        attrs['reported_http_status'] = status
    return attrs


def validation_issue(exc: ValueError) -> str:
    """反馈字段与原因，不复制整条报告或 Pydantic 的 input_value。"""
    if hasattr(exc, 'errors'):
        return '; '.join('.'.join(map(str, error['loc'])) + ': ' + error['msg']
                         for error in exc.errors(include_input=False, include_url=False)[:4])
    return str(exc)
