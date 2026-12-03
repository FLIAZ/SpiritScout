"""按需测试资料代理并执行单次资料命令，不改动会话目标出口。"""
from __future__ import annotations

import asyncio
import json
import math
import time
import uuid
from collections import OrderedDict
from typing import Any
from urllib.parse import urlsplit

import httpx

from spiritscout.core.exceptions import SpiritScoutError
from spiritscout.resources.proxy_pool import ProxyPool, node_fingerprint, node_kind
from spiritscout.tools.sandbox import reference_environment, sandbox_exec
from spiritscout.tools.spec import (
    ActionCategory,
    RiskLevel,
    ToolKind,
    ToolResult,
    ToolSpec,
)
from spiritscout.traffic.benchmark import node_proxy
from spiritscout.traffic.bridge import EgressBridge

PROBE_NAME = 'reference_proxy_probe'
EXEC_NAME = 'reference_proxy_exec'
_PROBE_TTL = 300


def _schema(description: str, properties: dict, required: list[str]) -> dict:
    return {'description': description, 'inputSchema': {
        'type': 'object', 'additionalProperties': False,
        'properties': properties, 'required': required}}


CATALOG = {
    PROBE_NAME: {'server': 'builtin', 'tool': PROBE_NAME, 'schema': _schema(
        '资料代理：联网直连失败时按需测试代理池。url 为本次所需的文档、GitHub 源码或依赖地址；'
        '并发测试全部真实节点，返回可用性、HTTP 状态和延迟，由你选择节点，再用 reference_proxy_exec 执行资料命令。'
        '只读取响应头，不跟随重定向，不证明克隆或下载成功。probe_id+offset 可分页读取同次结果，不重测。'
        '仅用于资料获取；代理可达不扩大测试授权，不替换靶场固定出口。',
        {'url': {'type': 'string'}, 'probe_id': {'type': 'string'},
         'offset': {'type': 'integer', 'minimum': 0},
         'limit': {'type': 'integer', 'minimum': 1, 'maximum': 20},
         'timeout': {'type': 'number', 'minimum': 1, 'maximum': 30}}, [])},
    EXEC_NAME: {'server': 'builtin', 'tool': EXEC_NAME, 'schema': _schema(
        '通过你选定的资料代理执行一次沙箱命令（git/curl/Python 等）。'
        'probe_id、node_id 必须来自当前会话 5 分钟内的可用探测结果。'
        '仅执行资料获取命令，不混入靶场访问或扫描；action 如实声明，仍走现有审批。'
        '代理认证由程序管理，不返回节点密钥；只影响此次命令，结束或取消即回收，不自动重放。',
        {'probe_id': {'type': 'string'}, 'node_id': {'type': 'string'},
         'code': {'type': 'string'}, 'language': {'type': 'string', 'enum': ['shell', 'python']},
         'timeout': {'type': 'number', 'minimum': 1, 'maximum': 300},
         'action': {'type': 'string', 'enum': [a.value for a in ActionCategory]}},
        ['probe_id', 'node_id', 'code', 'action'])},
}

SPECS = {
    PROBE_NAME: ToolSpec(name=PROBE_NAME, kind=ToolKind.BUILTIN, risk=RiskLevel.READONLY,
        allowed_params={'url', 'probe_id', 'offset', 'limit', 'timeout'}, strict_params=True,
        target_params=(), description=CATALOG[PROBE_NAME]['schema']['description']),
    EXEC_NAME: ToolSpec(name=EXEC_NAME, kind=ToolKind.BUILTIN, risk=RiskLevel.READONLY,
        allowed_params={'probe_id', 'node_id', 'code', 'language', 'timeout', 'action'},
        required_params=('probe_id', 'node_id', 'code', 'action'), strict_params=True,
        action_required=True, automatic_replay=False, target_params=(),
        description=CATALOG[EXEC_NAME]['schema']['description']),
}


def _timeout(value: Any, maximum: int) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 1 <= value <= maximum:
        raise ValueError(f'timeout 必须为 1–{maximum} 秒')
    return float(value)


def _result(name: str, data: dict, error: str = '') -> ToolResult:
    if error:
        data = {**data, 'error': error}
    return ToolResult(tool=name, ok=not error, returncode=1 if error else 0, error=error,
        stdout=json.dumps(data, ensure_ascii=False, separators=(',', ':')),
        parsed={**data, 'retryable': False})


class ReferenceProxies:
    """只保留会话内探测证明；不保存代理凭据或改变全局环境。"""

    def __init__(self) -> None:
        self.probes: OrderedDict[str, dict] = OrderedDict()
        self.semaphore = asyncio.Semaphore(8)

    async def _test(self, key: str, node: dict, url: str, timeout: float) -> dict:
        result = {'node_id': key, 'name': node['name'][:128], 'type': node['type'],
                  'status': 'unavailable', 'http_status': None, 'latency_ms': None}
        async with self.semaphore:
            try:
                async with node_proxy(node) as address:
                    started = time.perf_counter()
                    async with httpx.AsyncClient(proxy=address, trust_env=False, timeout=timeout,
                            follow_redirects=False) as client:
                        async with client.stream('GET', url) as response:
                            result.update(http_status=response.status_code,
                                latency_ms=round((time.perf_counter() - started) * 1000, 2),
                                status='available' if 200 <= response.status_code < 400 else 'http_error')
            except (TimeoutError, httpx.TimeoutException):
                result['status'] = 'timeout'
            except SpiritScoutError as exc:
                result.update(status='runtime_error', error=str(exc))
            except (httpx.HTTPError, OSError, ValueError):
                # SDK 异常可能包含认证 URL；公开结果只给失败类别。
                pass
        return result

    def _snapshot(self, probe_id: str) -> dict:
        snapshot = self.probes.get(probe_id)
        if snapshot is None or time.monotonic() >= snapshot['expires']:
            self.probes.pop(probe_id, None)
            raise ValueError('探测结果不存在或已过期，请重新测试资料地址')
        return snapshot

    def _page(self, probe_id: str, offset: int, limit: int) -> ToolResult:
        snapshot = self._snapshot(probe_id)
        rows = snapshot['nodes']
        available = sum(row['status'] == 'available' for row in rows)
        data = {'probe_id': probe_id, 'url': snapshot['url'], 'total': len(rows),
                'available': available, 'nodes': rows[offset:offset + limit],
                'next_offset': offset + limit if offset + limit < len(rows) else None,
                'valid_for_seconds': max(0, int(snapshot['expires'] - time.monotonic())),
                'note': '由模型选择可用 node_id；探测只证明此地址的响应头可达，未跟随重定向。'}
        return _result(PROBE_NAME, data, '' if available else '没有节点通过此资料地址的探测；请查看失败类别，不自动改换任务出口')

    async def probe(self, url: str = '', probe_id: str = '', offset: int = 0,
                    limit: int = 10, timeout: float = 5, *, resources=None, **_: Any) -> ToolResult:
        try:
            if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 20:
                raise ValueError('offset >= 0，limit 为 1–20 整数')
            if not isinstance(probe_id, str):
                raise ValueError('probe_id 必须为当前会话的探测编号')
            if probe_id:
                return self._page(probe_id, offset, limit)
            timeout = _timeout(timeout, 30)
            if not isinstance(url, str) or not url or len(url) > 4096:
                raise ValueError('请提供本次资料地址 url')
            parsed = urlsplit(url)
            if parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username is not None or parsed.password is not None:
                raise ValueError('资料地址必须为不含用户认证信息的 HTTP(S) URL')
            if resources is None:
                raise ValueError('当前会话未装配代理池')
            data, _ = ProxyPool(resources)._read()
            nodes = {key: node for key, node in data['nodes'].items() if node_kind(node) == 'proxy'}
            if not nodes:
                return _result(PROBE_NAME, {'total': 0, 'available': 0, 'nodes': []}, '代理池没有真实节点')
            tasks = [asyncio.create_task(self._test(key, node, url, timeout)) for key, node in nodes.items()]
            try:
                rows = await asyncio.gather(*tasks)
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            rows.sort(key=lambda row: (row['status'] != 'available', row['latency_ms'] or float('inf'), row['node_id']))
            probe_id = uuid.uuid4().hex
            self.probes[probe_id] = {'url': url, 'expires': time.monotonic() + _PROBE_TTL,
                'nodes': rows, 'fingerprints': {key: node_fingerprint(node) for key, node in nodes.items()}}
            while len(self.probes) > 16:
                self.probes.popitem(last=False)
            return self._page(probe_id, offset, limit)
        except (ValueError, OSError) as exc:
            return _result(PROBE_NAME, {}, str(exc))

    async def execute(self, probe_id: str, node_id: str, code: str, action: str,
                      language: str = 'shell', timeout: float = 60, *, resources=None, **context: Any) -> ToolResult:
        try:
            if not isinstance(probe_id, str) or not isinstance(node_id, str):
                raise ValueError('probe_id/node_id 必须为当前会话的探测编号和节点编号')
            snapshot = self._snapshot(probe_id)
            if not any(row['node_id'] == node_id and row['status'] == 'available' for row in snapshot['nodes']):
                raise ValueError('所选节点未通过这次资料地址探测，请选择可用节点')
            if not isinstance(code, str) or not code.strip() or not isinstance(language, str) or language not in {'shell', 'python'}:
                raise ValueError('需要资料获取 code，language 为 shell/python')
            if not isinstance(action, str) or action not in {a.value for a in ActionCategory}:
                raise ValueError('必须如实声明本次命令的 action')
            timeout = _timeout(timeout, 300)
            if resources is None:
                raise ValueError('当前会话未装配代理池')
            data, _ = ProxyPool(resources)._read()
            node = data['nodes'].get(node_id)
            if node is None or node_fingerprint(node) != snapshot['fingerprints'].get(node_id):
                raise ValueError('节点已删除或配置已变化，请重新测试资料地址')
            async with node_proxy(node) as address:
                bridge = EgressBridge(address)
                try:
                    await bridge.start()
                    environment = {key: address for key in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY',
                                                            'http_proxy', 'https_proxy', 'all_proxy')}
                    environment.update(SPIRITSCOUT_EGRESS_SOCKET=bridge.path, NO_PROXY='', no_proxy='')
                    token = reference_environment.set(environment)
                    try:
                        result = await sandbox_exec(code=code, language=language, timeout=timeout,
                            log_name='reference_proxy', **context)
                    finally:
                        reference_environment.reset(token)
                finally:
                    await bridge.close()
            result.tool = EXEC_NAME
            result.ok = result.ok and result.returncode == 0
            result.stdout = f'退出码 {result.returncode}\n' + result.stdout
            if result.stderr:
                result.stdout += '\n标准错误：\n' + result.stderr
            if result.error:
                result.stdout += '\n执行错误：' + result.error
            result.parsed.update(reference_proxy={'probe_id': probe_id, 'node_id': node_id, 'url': snapshot['url']}, retryable=False)
            return result
        except (ValueError, SpiritScoutError, OSError) as exc:
            # 已知的节点启动/验证错误不含节点认证 URL；不回退目标通道。
            return _result(EXEC_NAME, {'probe_id': probe_id, 'node_id': node_id}, str(exc))


def register(registry, catalog: dict) -> None:
    runtime = ReferenceProxies()
    registry.register_builtin(PROBE_NAME, runtime.probe, SPECS[PROBE_NAME])
    registry.register_builtin(EXEC_NAME, runtime.execute, SPECS[EXEC_NAME])
    catalog.update(CATALOG)
