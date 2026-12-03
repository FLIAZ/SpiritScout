import asyncio
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from spiritscout.resources.proxy_pool import ProxyPool
from spiritscout.resources.store import ResourceStore
from spiritscout.traffic.egress import bind, mihomo_config, session_egress, upstream
from spiritscout.traffic.proxy import tool_environment


class EgressTests(unittest.IsolatedAsyncioTestCase):
    def test_session_brief_projects_fixed_route_without_credentials(self):
        from spiritscout.web.sessions import Session

        with tempfile.TemporaryDirectory() as root:
            session = Session(session_id='route-view', mode='src', target='example.test',
                              workspace=Path(root))
            self.assertIsNone(session.brief()['proxy_route'])
            session.launch_request = {'proxy_plan_id': 'direct'}
            self.assertEqual(session.brief()['proxy_route'], {'id': 'direct'})
            binding = {'id': 'proxy-fixture', 'name': '创建时的方案',
                       'verification': 'verified_at_start', 'exit_ip': '8.8.8.8',
                       'password': 'private-password', 'nodes': [{
                           'name': '节点 A', 'type': 'http', 'server': 'proxy.test', 'port': 8080,
                           'username': 'private-user', 'password': 'private-node-password'}]}
            session.request = {'proxy_binding': binding, 'proxy_plan_id': 'proxy-fixture'}
            view = session.brief()['proxy_route']
            self.assertEqual(view['name'], '创建时的方案')
            self.assertEqual(view['exit_ip'], '8.8.8.8')
            self.assertEqual(view['nodes'], [{'name': '节点 A', 'type': 'http',
                                             'server': 'proxy.test', 'port': 8080}])
            self.assertNotIn('private-', json.dumps(view))
            self.assertIn('password', binding, '展示不修改持久快照')

    def test_mihomo_runtime_explicit_override_and_shared_detection(self):
        from spiritscout.traffic.mihomo import executable

        with tempfile.TemporaryDirectory() as root:
            binary = Path(root) / 'mihomo'
            with patch.dict(os.environ, {'SPIRITSCOUT_MIHOMO': str(binary)}):
                self.assertIsNone(executable())
                binary.write_text('#!/bin/sh\nexit 0\n')
                binary.chmod(0o755)
                self.assertEqual(executable(), str(binary))
                self.assertTrue(ProxyPool(ResourceStore(Path(root) / 'resources')).view()['mihomo_available'])

    async def test_unavailable_egress_fails_only_network_call_and_keeps_other_tools(self):
        from spiritscout.tools.registry import ToolRegistry
        from spiritscout.tools.spec import ToolKind, ToolResult, ToolSpec
        from spiritscout.traffic.proxy import EgressUnavailable

        registry = ToolRegistry(SimpleNamespace())
        async def network(**_):
            raise EgressUnavailable('固定代理不可用，未回退直连')
        async def offline(**_):
            return ToolResult(tool='offline', ok=True)
        registry.register_builtin('network', network, ToolSpec(name='network', kind=ToolKind.BUILTIN))
        registry.register_builtin('offline', offline, ToolSpec(name='offline', kind=ToolKind.BUILTIN))
        result = await registry.call('network', {})
        self.assertFalse(result.ok)
        self.assertEqual(result.effect_status, 'none')
        self.assertTrue((await registry.call('offline', {})).ok)

    async def test_resume_egress_failure_interrupts_current_run_and_preserves_prior_summary(self):
        from spiritscout.config.settings import SystemConfig, WorkspaceConfig
        from spiritscout.web.sessions import Session, SessionManager

        with tempfile.TemporaryDirectory() as root:
            cfg = SystemConfig(workspace=WorkspaceConfig(root=root))
            manager = SessionManager(cfg, [])
            workspace = manager.root / 'sess-resume-fixture'
            workspace.mkdir()
            session = Session(session_id='sess-resume-fixture', mode='src', target='https://example.test/',
                workspace=workspace, status='running', resume_prev_status='completed', summary={'previous': 'result'},
                request={'proxy_binding': {'id': 'proxy-fixture'}})
            await manager._run(session, cfg, None, True, [], resume=True)
            self.assertEqual((session.status, session.phase), ('interrupted', 'interrupted'))
            self.assertEqual(session.summary, {'previous': 'result'})
            self.assertIn('续传未完成', session.error)

    async def test_fixed_exit_snapshot_survives_restart_and_changed_exit_fails(self):
        from spiritscout.traffic.proxy import executable

        if not executable():
            self.skipTest('需要本机录制网关')
        with tempfile.TemporaryDirectory() as root:
            store = ResourceStore(Path(root) / 'resources')
            pool = ProxyPool(store)
            result = pool.import_content('proxies:\n- {name: fixture, type: http, server: localhost, port: 8080}', 0)
            result = pool.save_plan('fixture', [result['nodes'][0]['id']], result['version'])
            workspace = Path(root) / 'session'
            workspace.mkdir()
            session = SimpleNamespace(session_id='fixture', workspace=workspace,
                                      request={'proxy_binding': bind(store, 'fixture', result['plans'][0]['id'])})
            with patch('spiritscout.traffic.egress.verify_exit', new=AsyncMock(return_value='8.8.8.8')):
                async with session_egress(store, session):
                    self.assertEqual(session.request['proxy_binding']['exit_ip'], '8.8.8.8')
                    env = await tool_environment(workspace)
                    self.assertTrue(Path(env['SPIRITSCOUT_EGRESS_SOCKET']).is_socket())
            self.assertFalse(Path(env['SPIRITSCOUT_EGRESS_SOCKET']).exists())
            with self.assertRaisesRegex(ValueError, '未回退直连'):
                await tool_environment(workspace)
            with patch('spiritscout.traffic.egress.verify_exit', new=AsyncMock(return_value='1.1.1.1')):
                with self.assertRaisesRegex(Exception, '公网出口已改变'):
                    async with session_egress(store, session):
                        self.fail('改变出口后不能开工')

    @unittest.skipUnless(os.environ.get('SPIRITSCOUT_RUN_LOCAL_BROWSER_TEST') == '1', '按需启用本机真实浏览器验证')
    async def test_real_browser_through_isolated_stdio_and_recording_gateway(self):
        from spiritscout.config.settings import McpServerConfig
        from spiritscout.platform_support import chrome_executable
        from spiritscout.tools.mcp_client import build_client
        from spiritscout.traffic import recorder
        from spiritscout.traffic.bridge import EgressBridge
        from spiritscout.traffic.proxy import SessionProxy, executable

        candidates = list(Path('.tools/chrome-mcp/npm-cache/_npx').glob('*/node_modules/@playwright/mcp/cli.js'))
        if not candidates or not executable() or not chrome_executable({}):
            self.skipTest('本机未准备 Chrome、录制网关或 Playwright MCP 缓存')
        async def serve(reader, writer):
            try:
                await reader.readuntil(b'\r\n\r\n')
                payload = b'<html><title>SpiritScout fixture</title><body>isolated-browser-ok</body></html>'
                writer.write(b'HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: ' +
                             str(len(payload)).encode() + b'\r\nConnection: close\r\n\r\n' + payload)
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()
        server = await asyncio.start_server(serve, '127.0.0.1', 0)
        port = server.sockets[0].getsockname()[1]
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root)
            proxy = SessionProxy(workspace)
            proxy.task = asyncio.create_task(proxy.serve(''))
            bridge = client = None
            try:
                await asyncio.wait_for(asyncio.shield(proxy.ready), 20)
                bridge = EgressBridge(proxy.address)
                await bridge.start()
                proxy.egress_socket = bridge.path
                env = await proxy.environment()
                env.update(SPIRITSCOUT_CHROME_MODE='headless', SPIRITSCOUT_CHROME_MCP_CLI=str(candidates[0].resolve()),
                    SPIRITSCOUT_CHROME_EXECUTABLE=chrome_executable({}), SPIRITSCOUT_CHROME_OUTPUT_DIR=str(workspace / 'browser-output'))
                client = build_client(McpServerConfig(name='chrome', command='python', args=['-m', 'spiritscout.tools.chrome_mcp'], env=env))
                await client.start()
                result = await client.call('browser_navigate', {'url': f'http://127.0.0.1:{port}/'}, timeout=30)
                self.assertFalse(result['is_error'], result['text'][:1600])
                page = await client.call('browser_evaluate', {'function': '() => document.body.textContent'}, timeout=15)
                self.assertFalse(page['is_error'], page['text'][:1600])
                self.assertIn('isolated-browser-ok', page['text'])
                await client.close()
                client = None
                await proxy.stop()
                self.assertGreaterEqual(recorder.summary(workspace)['total'], 1)
            finally:
                if client:
                    await client.close()
                if bridge:
                    await bridge.close()
                await proxy.stop()
                server.close()
                await server.wait_closed()

    @unittest.skipUnless(shutil.which('bwrap'), '需要本机 bubblewrap')
    async def test_real_isolated_command_can_use_bridge_but_not_direct_socket(self):
        from spiritscout.tools.egress_isolation import isolate_command
        from spiritscout.traffic.bridge import EgressBridge

        requests = []
        async def serve(reader, writer):
            try:
                requests.append(await reader.readuntil(b'\r\n\r\n'))
                writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: 7\r\nConnection: close\r\n\r\nfixture')
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()
        server = await asyncio.start_server(serve, '127.0.0.1', 0)
        port = server.sockets[0].getsockname()[1]
        bridge = EgressBridge(f'http://127.0.0.1:{port}')
        await bridge.start()
        env = {**os.environ, 'SPIRITSCOUT_EGRESS_SOCKET': bridge.path,
               'HTTP_PROXY': f'http://127.0.0.1:{port}', 'HTTPS_PROXY': f'http://127.0.0.1:{port}',
               'NO_PROXY': '', 'no_proxy': ''}
        script = '''import socket,sys,urllib.request
try:
 socket.create_connection(("127.0.0.1",int(sys.argv[1])), timeout=.3)
 raise AssertionError("direct connection escaped isolation")
except OSError:
 pass
assert urllib.request.urlopen("http://fixture.invalid/", timeout=5).read() == b"fixture"
print("isolated-proxy-ok")
'''
        process = None
        try:
            process = await asyncio.create_subprocess_exec(*isolate_command([sys.executable, '-c', script, str(port)], env),
                env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            output, error = await asyncio.wait_for(process.communicate(), 10)
            self.assertEqual(process.returncode, 0, error.decode())
            self.assertIn(b'isolated-proxy-ok', output)
            self.assertIn(b'GET http://fixture.invalid/', requests[0])
            from spiritscout.tools.sandbox import sandbox_exec

            with tempfile.TemporaryDirectory() as workspace:
                (Path(workspace) / 'traffic-ca').mkdir()
                with patch('spiritscout.traffic.proxy.tool_environment', new=AsyncMock(return_value=env)):
                    result = await sandbox_exec(script.replace('int(sys.argv[1])', str(port)),
                                                language='python', workspace_root=workspace)
                self.assertEqual(result.returncode, 0, result.error + result.stderr)
                self.assertIn('isolated-proxy-ok', result.stdout)
        finally:
            if process and process.returncode is None:
                process.kill()
                await process.wait()
            await bridge.close()
            server.close()
            await server.wait_closed()

    async def test_required_proxy_never_returns_direct_environment(self):
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root)
            (workspace / 'meta.json').write_text(json.dumps({'request': {'proxy_binding': {'id': 'proxy-fixture'}}}))
            with self.assertRaisesRegex(ValueError, '未回退直连'):
                await tool_environment(workspace)
            (workspace / 'meta.json').write_text('{}')
            self.assertEqual(await tool_environment(workspace), {})
            (workspace / 'meta.json').write_text('generic-workspace-fixture')
            self.assertEqual(await tool_environment(workspace), {})
            from spiritscout.traffic.proxy import _REQUIRED

            _REQUIRED.add(str(workspace.resolve()))
            try:
                with self.assertRaisesRegex(ValueError, '未回退直连'):
                    await tool_environment(workspace)
            finally:
                _REQUIRED.discard(str(workspace.resolve()))

    async def test_missing_snapshot_fails_before_entering_execution(self):
        with tempfile.TemporaryDirectory() as root:
            store = ResourceStore(root)
            session = SimpleNamespace(request={'proxy_binding': {'id': 'proxy-fixture'}}, session_id='fixture', workspace=Path(root))
            with self.assertRaisesRegex(Exception, '快照缺失'):
                async with session_egress(store, session):
                    self.fail('不得执行目标任务')

    def test_binding_keeps_credentials_private_and_chain_order_fixed(self):
        with tempfile.TemporaryDirectory() as root:
            store = ResourceStore(root)
            pool = ProxyPool(store)
            result = pool.import_content('proxies:\n- {name: a, type: http, server: localhost, port: 8080, password: secret-fixture}', 0)
            result = pool.save_plan('fixture', [result['nodes'][0]['id']], result['version'])
            public = bind(store, 'fixture', result['plans'][0]['id'])
            self.assertNotIn('secret-fixture', json.dumps(public))
            pool.import_content('proxies:\n- {name: a, type: http, server: localhost, port: 8080, password: updated-fixture}', result['version'])
            copied = bind(store, 'child', result['plans'][0]['id'], source_session='fixture')
            self.assertEqual(copied['id'], public['id'])
            self.assertEqual(store.setting('session_egress', 'child')['data']['nodes'][0]['password'], 'secret-fixture')
            self.assertEqual(pool.snapshot(result['plans'][0]['id'])['nodes'][0]['password'], 'updated-fixture')
            store.remove_session('fixture')
            self.assertIsNone(store.setting('session_egress', 'fixture'))
            self.assertIsNotNone(store.setting('session_egress', 'child'))
            node = pool.snapshot(result['plans'][0]['id'])['nodes'][0]
            config = mihomo_config([node, node], 12345)
            self.assertEqual(config['proxies'][1]['dialer-proxy'], 'hop-0')
            self.assertEqual(config['rules'], ['MATCH,hop-1'])
            self.assertNotIn('dialer-proxy', config['proxies'][0])
            self.assertIn('updated-fixture', upstream(node))
            self.assertIn('secret-fixture', upstream(store.setting('session_egress', 'child')['data']['nodes'][0]))

    async def test_reference_execution_requires_fresh_selected_node_and_preserves_exit(self):
        from contextlib import asynccontextmanager

        from spiritscout.tools.registry import ToolRegistry
        from spiritscout.tools.sandbox import reference_environment
        from spiritscout.tools.spec import ToolResult
        from spiritscout.traffic.reference import EXEC_NAME, ReferenceProxies

        with tempfile.TemporaryDirectory() as root:
            store = ResourceStore(Path(root) / 'resources')
            view = ProxyPool(store).import_content(
                'proxies:\n- {name: reference, type: http, server: proxy.example, port: 8080, password: private-secret}', 0)
            key = view['nodes'][0]['id']
            workspace = Path(root) / 'session'
            workspace.mkdir()
            original = {'id': 'fixed', 'exit_ip': '8.8.8.8'}
            (workspace / 'meta.json').write_text(json.dumps({'request': {'proxy_binding': original}}))
            runtime = ReferenceProxies()
            with patch.object(runtime, '_test', new=AsyncMock(return_value={
                    'node_id': key, 'name': 'reference', 'type': 'http', 'status': 'available', 'latency_ms': 1})):
                probe = await runtime.probe(url='http://reference.invalid/', resources=store)
            args = {'probe_id': probe.parsed['probe_id'], 'node_id': key, 'code': 'exit 7', 'action': 'analysis'}
            captured = {}
            @asynccontextmanager
            async def proxy(_):
                yield 'http://local:runtime-token@127.0.0.1:12345'
            async def execute(**kwargs):
                captured.update(kwargs)
                captured['environment'] = reference_environment.get()
                return ToolResult(tool='sandbox_exec', ok=True, returncode=7, stderr='download failed')
            from spiritscout.traffic.reference import SPECS
            registry = ToolRegistry(SimpleNamespace(), max_retries=3)
            registry.register_builtin(EXEC_NAME, runtime.execute, SPECS[EXEC_NAME])
            with patch('spiritscout.traffic.reference.node_proxy', proxy), \
                 patch('spiritscout.traffic.reference.sandbox_exec', side_effect=execute) as run:
                missing = await registry.call(EXEC_NAME, {k: v for k, v in args.items() if k != 'action'}, resources=store)
                self.assertFalse(missing.ok)
                run.assert_not_called()
                result = await registry.call(EXEC_NAME, args, resources=store, workspace_root=str(workspace))
                self.assertFalse(result.ok)
                self.assertEqual(result.returncode, 7)
                self.assertIn('download failed', result.stdout)
                self.assertEqual(run.call_count, 1, '资料命令失败不得自动重放')
                environment = captured['environment']
                self.assertIsNone(reference_environment.get())
                self.assertFalse(Path(environment['SPIRITSCOUT_EGRESS_SOCKET']).exists())
                self.assertNotIn('private-secret', json.dumps(environment))
                self.assertNotIn('SSL_CERT_FILE', environment)
                from spiritscout.traffic.proxy import EgressUnavailable
                with self.assertRaises(EgressUnavailable) as raised:
                    await tool_environment(workspace)
                self.assertIn('未回退直连', str(raised.exception))
                self.assertEqual(json.loads((workspace / 'meta.json').read_text())['request']['proxy_binding'], original)
                ProxyPool(store).import_content(
                    'proxies:\n- {name: reference, type: http, server: proxy.example, port: 8080, password: changed-secret}', view['version'])
                stale = await registry.call(EXEC_NAME, args, resources=store)
                self.assertFalse(stale.ok)
                self.assertIn('配置已变化', stale.stdout, '错误原因必须回到模型可见输出')
                self.assertEqual(run.call_count, 1, '配置变化不得使用过期探测证明')
                runtime.probes[args['probe_id']]['expires'] = 0
                self.assertFalse((await registry.call(EXEC_NAME, args, resources=store)).ok)
                self.assertEqual(run.call_count, 1)

    async def test_reference_execution_cancellation_closes_bridge_and_runtime(self):
        from contextlib import asynccontextmanager

        from spiritscout.tools.sandbox import reference_environment
        from spiritscout.traffic.reference import ReferenceProxies

        entered, cleaned, sockets = asyncio.Event(), asyncio.Event(), []
        with tempfile.TemporaryDirectory() as root:
            store = ResourceStore(root)
            view = ProxyPool(store).import_content('proxies:\n- {name: fixture, type: http, server: proxy.example, port: 8080}', 0)
            key = view['nodes'][0]['id']
            runtime = ReferenceProxies()
            with patch.object(runtime, '_test', new=AsyncMock(return_value={
                    'node_id': key, 'status': 'available', 'latency_ms': 1})):
                probe = await runtime.probe(url='http://reference.invalid/', resources=store)
            @asynccontextmanager
            async def proxy(_):
                try:
                    yield 'http://127.0.0.1:12345'
                finally:
                    cleaned.set()
            async def execute(**kwargs):
                sockets.append(reference_environment.get()['SPIRITSCOUT_EGRESS_SOCKET'])
                entered.set()
                await asyncio.Event().wait()
            with patch('spiritscout.traffic.reference.node_proxy', proxy), \
                 patch('spiritscout.traffic.reference.sandbox_exec', side_effect=execute):
                task = asyncio.create_task(runtime.execute(probe.parsed['probe_id'], key, 'read', 'analysis', resources=store))
                await asyncio.wait_for(entered.wait(), 2)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            self.assertTrue(cleaned.is_set())
            self.assertTrue(all(not Path(path).exists() for path in sockets))

    async def test_real_reference_proxy_clones_git_in_sandbox_without_changing_exit(self):
        import subprocess
        from urllib.parse import urlsplit

        from spiritscout.tools.sandbox import sandbox_available
        from spiritscout.traffic.mihomo import executable
        from spiritscout.traffic.reference import ReferenceProxies

        if not executable() or not sandbox_available() or not shutil.which('git'):
            self.skipTest('需要已有 Mihomo、bubblewrap 和 git')
        requested = []
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            repo = root / 'repo.git'
            source = root / 'source'
            source.mkdir()
            def git(*args):
                subprocess.run(['git', *args], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            git('init', str(source))
            (source / 'README').write_text('reference-proxy-fixture\n')
            git('-C', str(source), 'add', 'README')
            git('-C', str(source), '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-m', 'fixture')
            git('clone', '--bare', str(source), str(repo))
            git('-C', str(repo), 'update-server-info')
            async def serve(reader, writer):
                try:
                    request = await reader.readuntil(b'\r\n\r\n')
                    if request.startswith(b'CONNECT '):
                        writer.write(b'HTTP/1.1 200 Connection Established\r\n\r\n')
                        await writer.drain()
                        request = await reader.readuntil(b'\r\n\r\n')
                    target = request.split(b' ', 2)[1].decode()
                    host = next(line.split(b':', 1)[1].strip().decode() for line in request.split(b'\r\n')
                                if line.lower().startswith(b'host:'))
                    requested.append('http://' + host + target if target.startswith('/') else target)
                    path = urlsplit(requested[-1]).path
                    file = (root / path.lstrip('/')).resolve()
                    exists = file.is_relative_to(repo) and file.is_file()
                    body = file.read_bytes() if exists else b''
                    status = 200 if exists else 404
                    writer.write(f'HTTP/1.1 {status} Fixture\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n'.encode() + body)
                    await writer.drain()
                finally:
                    writer.close()
                    await writer.wait_closed()
            async with await asyncio.start_server(serve, '127.0.0.1', 0) as server:
                port = server.sockets[0].getsockname()[1]
                store = ResourceStore(root / 'resources')
                view = ProxyPool(store).import_content(
                    f'proxies:\n- {{name: fixture, type: http, server: 127.0.0.1, port: {port}}}', 0)
                workspace = root / 'session'
                workspace.mkdir()
                (workspace / 'meta.json').write_text(json.dumps({'request': {'proxy_binding': {'id': 'fixed'}}}))
                runtime = ReferenceProxies()
                probe = await runtime.probe(url='http://127.0.0.2/repo.git/info/refs', resources=store, timeout=5)
                self.assertTrue(probe.ok, probe.stdout)
                self.assertEqual(probe.parsed['available'], 1)
                result = await runtime.execute(probe.parsed['probe_id'], view['nodes'][0]['id'],
                    'git clone http://127.0.0.2/repo.git checkout && cat checkout/README',
                    'analysis', resources=store, workspace_root=str(workspace), timeout=30)
                self.assertTrue(result.ok, result.stdout + result.error)
                self.assertIn('reference-proxy-fixture', result.stdout)
                self.assertGreater(len(requested), 2, '真实 git 应请求仓库元数据和对象')
                self.assertTrue(all(url.startswith('http://127.0.0.2/') for url in requested))
                self.assertEqual((await runtime.probe(probe_id=probe.parsed['probe_id'], resources=store)).parsed['available'], 1)
                self.assertEqual(json.loads((workspace / 'meta.json').read_text())['request']['proxy_binding'], {'id': 'fixed'})
