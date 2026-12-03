import asyncio
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from spiritscout.agents.js_reverse import _route_observations, analyze_script
from spiritscout.blackboard import Blackboard
from spiritscout.blackboard.hypotheses import upsert
from spiritscout.core.models import AgentType, BlackboardLayer
from spiritscout.resources.session_secrets import (
    MAX_JS_SOURCE_BYTES,
    MAX_SECRET_BYTES,
    SessionSecrets,
)


class JSIntelTests(unittest.TestCase):
    def test_source_view_capacity_does_not_raise_credential_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = SessionSecrets(tmp)
            secret = vault.save('x' * MAX_SECRET_BYTES, source='https://fixture.invalid/', kind='token')
            self.assertTrue(secret['secret_ref'])
            with self.assertRaises(ValueError):
                vault.save('x' * (MAX_SECRET_BYTES + 1), source='https://fixture.invalid/', kind='token')
            with self.assertRaises(ValueError):
                vault.save('x' * (MAX_JS_SOURCE_BYTES + 1), source='https://fixture.invalid/', kind='js_source')

    def test_repeated_hypothesis_merges_into_stable_identity_and_keeps_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            bb = Blackboard(Path(tmp) / "bb.db")
            self.addCleanup(bb.close)
            first = upsert(
                bb, claim="接口可能存在对象级权限边界", subject="https://a.test/api/user",
                test_type="idor", asset_refs=["asset:script@1"],
                expected_signal="替换对象 ID 后返回其他用户数据",
                next_minimal_experiment="使用两个授权账号比较同一对象请求",
                stop_condition="服务端始终按会话身份约束对象归属",
                technical_basis={"technologies": "REST", "rationale": "脚本暴露 user_id 参数"},
                actor="js-reverse", agent_type=AgentType.JS_REVERSE,
            )
            second = upsert(
                bb, claim="接口可能存在对象级权限边界", subject="https://a.test/api/user",
                test_type="idor", asset_refs=["asset:endpoint@2"],
                counter_signal="跨账号请求被拒绝或只返回当前账号对象",
                technical_basis={"technologies": ["GraphQL"], "tags": ["idor"]},
                actor="js-reverse", agent_type=AgentType.JS_REVERSE,
            )

            rows = [row for row in bb.query(BlackboardLayer.TOPOLOGY)
                    if row["data"].get("hypothesis_contract") is True]
            self.assertEqual(len(rows), 1)
            self.assertEqual(first["hypothesis_ref"].split("@")[0],
                             second["hypothesis_ref"].split("@")[0])
            self.assertEqual(rows[0]["data"]["asset_refs"], [
                "asset:script@1", "asset:endpoint@2",
            ])
            self.assertIn("两个授权账号", rows[0]["data"]["next_minimal_experiment"])
            self.assertIn("对象归属", rows[0]["data"]["stop_condition"])
            self.assertEqual(rows[0]["data"]["technical_basis"]["technologies"], ["REST", "GraphQL"])
            self.assertEqual(rows[0]["data"]["technical_basis"]["tags"], ["idor"])

    def test_redaction_preserves_schema_keys_and_existing_references(self):
        from spiritscout.resources.session_secrets import protect_values

        reference = 'secret-012345abcdef'
        self.assertEqual(protect_values({'host': 'host', 'reference': reference}, {'host': reference}),
                         {'host': reference, 'reference': reference})
        self.assertEqual(protect_values(reference, {'secret': reference}), reference)

    def test_reveal_is_explicit_session_scoped_and_audited_without_plaintext(self):
        from spiritscout.resources.store import ResourceStore
        from spiritscout.web.proxies import mount_proxies

        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root)
            reference = SessionSecrets(workspace).save('reveal-fixture-value', source='https://example.com/', kind='token')['secret_ref']
            session = SimpleNamespace(workspace=workspace, audit_path=workspace / 'audit.jsonl')
            app = FastAPI()
            mount_proxies(app, ResourceStore(workspace / 'resources'), SimpleNamespace(get=lambda key: session if key == 'fixture' else None))
            with TestClient(app) as client:
                url = f'/api/sessions/fixture/secrets/{reference}/reveal'
                self.assertEqual(client.post(url, json={'target': 'https://example.com/'}).status_code, 422)
                self.assertEqual(client.post(url, json={'confirm': True, 'target': 'https://evil.test/'}).status_code, 422)
                response = client.post(url, json={'confirm': True, 'target': 'https://example.com/'})
                self.assertEqual(response.json()['value'], 'reveal-fixture-value')
                self.assertEqual(response.headers['cache-control'], 'no-store')
            audit = session.audit_path.read_text()
            self.assertIn('secret.revealed', audit)
            self.assertNotIn('reveal-fixture-value', audit)

    def test_secret_encrypted_and_reusable_within_origin(self):
        with tempfile.TemporaryDirectory() as root:
            vault = SessionSecrets(root)
            data = analyze_script('const apiKey="private-fixture-value";fetch("/api/user?token=private-fixture-value");\n//# sourceMappingURL=app.js.map',
                                  'https://example.com/static/app.js', vault)
            self.assertNotIn('private-fixture-value', json.dumps(data))
            self.assertTrue(any(route.startswith('/api/user?token=secret-') for route in data['routes']))
            self.assertEqual(data['source_maps'], ['https://example.com/static/app.js.map'])
            ref = data['secrets'][0]['secret_ref']
            self.assertEqual(vault.resolve(ref, 'https://example.com/api/user'), 'private-fixture-value')
            with self.assertRaises(ValueError):
                vault.resolve(ref, 'https://other.example/api/user')
            self.assertNotIn(b'private-fixture-value', vault.store.path.read_bytes())

    def test_static_calls_keep_distinct_methods_for_the_same_route(self):
        with tempfile.TemporaryDirectory() as root:
            data = analyze_script(
                'fetch("/api/user"); fetch("/api/user", {method: "POST"}); '
                'axios.delete("/api/user")',
                'https://example.com/app.js', SessionSecrets(root))
            self.assertEqual({(item['route'], item['method']) for item in data['endpoint_hints']}, {
                ('/api/user', 'GET'), ('/api/user', 'POST'), ('/api/user', 'DELETE'),
            })
            self.assertEqual({(item['route'], item['method']) for item in _route_observations(data)}, {
                ('/api/user', 'GET'), ('/api/user', 'POST'), ('/api/user', 'DELETE'),
            })

    def test_static_media_and_bare_origins_are_not_endpoint_candidates(self):
        with tempfile.TemporaryDirectory() as root:
            data = analyze_script(
                'const logo="https://cdn.example.com/logo.svg"; '
                'const video="/api/banner.mp4"; const origin="https://api.example.com"; '
                'fetch("/api/user");',
                'https://example.com/app.js', SessionSecrets(root))

            observations = _route_observations(data)
            from spiritscout.agents.js_reverse import _is_api_observation

            accepted = {item['route'] for item in observations
                        if _is_api_observation(item, data['script_url'])}
            self.assertEqual(accepted, {'/api/user'})

    def test_ast_tracks_request_config_and_axios_instance_parameters(self):
        with tempfile.TemporaryDirectory() as root:
            data = analyze_script('''
                import http from 'axios';
                const prefix = '/v1';
                const api = http.create({baseURL: prefix});
                const options = {method: 'PATCH', body: JSON.stringify({id, name: 'test'})};
                fetch('/api/' + 'users', options);
                api.post('/orders', {productId: 1}, {params: {tenantId}, headers: {'X-Trace': trace}});
            ''', 'https://example.com/static/app.js', SessionSecrets(root))
            fetch, axios = data['endpoint_hints']
            self.assertEqual((fetch['route'], fetch['method']), ('/api/users', 'PATCH'))
            self.assertEqual(fetch['param_locations'], {'id': 'json', 'name': 'json'})
            self.assertEqual((axios['route'], axios['method']), ('/v1/orders', 'POST'))
            self.assertEqual(axios['param_locations'], {
                'productId': 'json', 'tenantId': 'query', 'X-Trace': 'header'})
            self.assertGreater(fetch['line'], 1)
            self.assertFalse(data['static_analysis']['partial'])

    def test_ast_keeps_dynamic_methods_unknown_and_does_not_parse_comments_as_calls(self):
        with tempfile.TemporaryDirectory() as root:
            data = analyze_script('''
                // fetch('/api/comment', {method: 'DELETE'});
                const note = "axios.delete('/api/string')";
                fetch('/api/dynamic', {method});
                fetch('/api/spread', {...options});
                fetch(`/api/users/${userId}`);
                function custom(fetch) {fetch('/api/local');}
            ''', 'https://example.com/app.js', SessionSecrets(root))
            self.assertEqual([(h['route'], h['method']) for h in data['endpoint_hints']], [
                ('/api/dynamic', 'UNKNOWN'), ('/api/spread', 'UNKNOWN'), ('', 'GET')])
            self.assertEqual(data['static_analysis']['unresolved_calls'], 3)
            self.assertNotIn('/api/comment', data['routes'])

    def test_ast_does_not_reuse_shadowed_mutated_or_forward_constants(self):
        from spiritscout.tools.js_static import requests

        data = requests('''
            const method = 'DELETE';
            function f(method) { fetch('/api/scoped', {method}); }
            const options = {method: 'POST'};
            options.method = runtimeMethod;
            fetch('/api/mutated', options);
            fetch('/api/forward', future);
            const future = {method: 'PUT'};
        ''')
        self.assertEqual([h['method'] for h in data['endpoint_hints']], ['UNKNOWN'] * 3)
        for source in ("import {fetch} from 'custom'; fetch('/api/x')",
                       "const {fetch}=custom; fetch('/api/x')",
                       "function f(){if(x){var fetch=custom};fetch('/api/x')}"):
            with self.subTest(source=source):
                self.assertEqual(requests(source)['endpoint_hints'], [])
        data = requests("const cfg={method:'POST'}; const alias=cfg; alias.method=method; fetch('/api/x',cfg)")
        self.assertEqual(data['endpoint_hints'][0]['method'], 'UNKNOWN')

    def test_ast_reports_syntax_failure_without_losing_valid_neighbor_call(self):
        from spiritscout.tools.js_static import requests

        data = requests("fetch('/api/valid'); const broken = ;")
        self.assertTrue(data['static_analysis']['partial'])
        self.assertTrue(data['static_analysis']['syntax_errors'])
        self.assertEqual(data['endpoint_hints'][0]['route'], '/api/valid')

    def test_large_source_preserves_candidates_without_claiming_complete_ast_or_method(self):
        from spiritscout.tools.js_static import requests

        source = '/*' + 'x' * (300 * 1024) + '*/fetch("/api/large", {method:"DELETE"});'
        data = requests(source)
        self.assertTrue(data['static_analysis']['partial'])
        self.assertEqual(data['static_analysis']['reason'], 'source_size_limit')
        self.assertEqual(data['endpoint_hints'][0]['route'], '/api/large')
        self.assertEqual(data['endpoint_hints'][0]['method'], 'UNKNOWN')

    def test_model_hints_merge_repeated_calls_and_keep_parameter_union(self):
        from spiritscout.agents.js_reverse import _hint_digest

        with tempfile.TemporaryDirectory() as root:
            data = analyze_script("axios.post('/api/user',{name});" * 200 +
                                  "axios.post('/api/user',{id});", 'https://example.com/app.js', SessionSecrets(root))
        hints = _hint_digest(data)
        self.assertEqual(len(hints), 1)
        self.assertEqual(hints[0]['param_locations'], {'name': 'json', 'id': 'json'})
        legacy = [{'route': '/api/user', 'method': 'POST', 'source': 'axios'}] * 80
        self.assertLess(len(json.dumps(hints)), len(json.dumps(legacy)))

    def test_ast_publication_uses_page_base_and_links_hypothesis_to_endpoint(self):
        from spiritscout.agents.js_reverse import JSReverseAgent
        from spiritscout.core.models import Scope

        with tempfile.TemporaryDirectory() as root:
            bb = Blackboard(Path(root) / 'bb.db')
            try:
                ctx = SimpleNamespace(for_agent=lambda key: ctx, shared_cache=None, blackboard=bb)
                agent = JSReverseAgent(ctx, enable_llm_planning=False)
                data = analyze_script("fetch('api/user', {method:'POST', body:JSON.stringify({userId})});",
                                      'https://example.com/static/app.js', SessionSecrets(root))
                data['document_url'] = 'https://example.com/workspace/index.html'
                data['analysis'] = {'hypotheses': [{
                    'claim': '需要核对对象归属', 'subject': '/workspace/api/user', 'test_type': '对象级权限'}]}
                agent._publish_script(data, Scope(allowed_domains=['example.com']))
                endpoints = [r for r in bb.query(BlackboardLayer.ASSET)
                             if r['data'].get('asset_type') == 'endpoint']
                self.assertEqual(len(endpoints), 1)
                endpoint = endpoints[0]
                self.assertEqual(endpoint['data']['value'], 'https://example.com/workspace/api/user')
                self.assertEqual(endpoint['data']['attrs']['param_locations'], {'userId': 'json'})
                hypothesis = next(r['data'] for r in bb.query(BlackboardLayer.TOPOLOGY)
                                  if r['data'].get('kind') == 'exploration')
                self.assertIn(f"asset:{endpoint['record_id']}@{endpoint['version']}", hypothesis['asset_refs'])
                data.pop('document_url')
                data['script_url'] = 'https://example.com/standalone.js'
                agent._publish_script(data, Scope(allowed_domains=['example.com']))
                assets = bb.query(BlackboardLayer.ASSET)
                self.assertEqual(sum(r['data'].get('asset_type') == 'endpoint' for r in assets), 1)
                standalone = next(r['data'] for r in assets if r['data'].get('value') == data['script_url'])
                self.assertEqual(standalone['attrs']['static_analysis']['unresolved_base_calls'], 1)
            finally:
                bb.close()


class SecretInjectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_analysis_retains_ownership_until_worker_exits(self):
        import threading

        from spiritscout.agents.js_reverse import _analyze_script

        entered, release, exited = threading.Event(), threading.Event(), threading.Event()
        def parse(*args):
            entered.set()
            release.wait(3)
            exited.set()
            return {}
        with patch('spiritscout.agents.js_reverse.analyze_script', side_effect=parse):
            task = asyncio.create_task(_analyze_script('source', 'https://example.com/app.js', None))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                task.cancel()
                await asyncio.sleep(0)
                self.assertFalse(task.done())
                task.cancel()
                await asyncio.sleep(0)
                self.assertFalse(task.done())
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertTrue(exited.is_set())
            finally:
                release.set()
                await asyncio.gather(task, return_exceptions=True)

    async def _script_projection(self, body, partition):
        from spiritscout.agents.js_reverse import JSReverseAgent
        from spiritscout.core.audit import NullAuditLogger
        from spiritscout.core.models import Scope
        from spiritscout.policy.scope import ScopeGuard

        class NetworkChunks(httpx.AsyncByteStream):
            async def __aiter__(self):
                offset = index = 0
                while offset < len(self.body):
                    size = partition[index % len(partition)]
                    yield self.body[offset:offset + size]
                    offset += size
                    index += 1

            def __init__(self, data):
                self.body = data

        base = 'https://fixture.invalid/'
        bodies = {'/': b'<script src="/large.js"></script><script src="/small.js"></script>',
                  '/large.js': body, '/small.js': b'axios.get("/api/small")'}
        requested = []

        def respond(request):
            requested.append(request.url.path)
            data = bodies[request.url.path]
            return httpx.Response(200, headers={'Content-Length': str(len(data))}, stream=NetworkChunks(data))

        original_client = httpx.AsyncClient
        with tempfile.TemporaryDirectory() as tmp:
            bb = Blackboard(Path(tmp) / 'bb.db')
            try:
                ctx = SimpleNamespace(shared_cache=None, blackboard=bb,
                    policy=SimpleNamespace(guard=ScopeGuard(Scope(allowed_urls=[base]))),
                    builtin_ctx={'workspace_root': tmp}, audit=NullAuditLogger())
                ctx.for_agent = lambda key: ctx
                agent = JSReverseAgent(ctx, enable_llm_planning=False)
                agent._llm_chat_json = AsyncMock(return_value={})
                with patch('spiritscout.agents.js_reverse.httpx.AsyncClient',
                           side_effect=lambda **kwargs: original_client(transport=httpx.MockTransport(respond), **kwargs)):
                    result = await agent.execute_step(SimpleNamespace(target=base), None, None, {'action': 'analyze'})
                self.assertTrue(result.ok, result.note)
                self.assertIn('已分析 2 份脚本', result.note)
                self.assertEqual(requested, ['/', '/large.js', '/small.js'])
                assets = [row['data'] for row in bb.query(BlackboardLayer.ASSET)]
                script = next(row for row in assets if row['asset_type'] == 'script' and row['value'] == base + 'large.js')
                self.assertEqual(script['fingerprint']['sha256'], hashlib.sha256(body).hexdigest())
                source = SessionSecrets(tmp).resolve(script['attrs']['script_ref'], base)
                self.assertLessEqual(len(source.encode()), MAX_JS_SOURCE_BYTES)
                payloads = [call.args[1] for call in agent._llm_chat_json.call_args_list]
                self.assertEqual(len(payloads), 2)
                self.assertTrue(all(len(payload['source']) <= 20000 for payload in payloads))
                # 独立工作区的引用 ID 不同；先证明它确实能读取对应源码，再按内容身份比较请求。
                for payload in payloads:
                    source_asset = next(row for row in assets if row['asset_type'] == 'script'
                                        and row['value'] == payload['script_url'])
                    self.assertEqual(payload['script_ref'], source_asset['attrs']['script_ref'])
                    saved = SessionSecrets(tmp).resolve(payload['script_ref'], payload['script_url'])
                    self.assertTrue(saved)
                    payload['script_ref'] = 'source-sha256:' + hashlib.sha256(saved.encode()).hexdigest()
                endpoints = {row['value'] for row in assets if row['asset_type'] == 'endpoint'}
                self.assertIn(base + 'api/small', endpoints)
                return source, payloads, endpoints
            finally:
                bb.close()

    async def test_network_partitions_preserve_source_and_model_projection(self):
        cap = 2 * 1024 * 1024
        tail = b';fetch("/api/edge")'
        cases = [('unicode', 'const text="汉🙂";fetch("/api/edge")'.encode())]
        for size in (cap - 1, cap, cap + 1, cap + 4096):
            cases.append((str(size), b'x' * (size - len(tail)) + tail))
        # fetch 本身跨越前缀边界，后续 URL 不含 /api/ 等其他锚点。
        cases.append(('anchor_boundary', b'x' * (cap - 3) + b';fetch("/boundary")'))
        for name, body in cases:
            expected = None
            partitions = ((len(body),), (65536,), (65535,), (1, 2, 3, 4096, 65537))
            if len(body) < 256:
                partitions += ((1,),)
            for partition in partitions:
                with self.subTest(case=name, partition=partition):
                    result = await self._script_projection(body, partition)
                    if expected is None:
                        expected = result
                    else:
                        self.assertEqual(result, expected, '传输分包不应改变源码视图、接口发现或模型请求')
                    source, _, endpoints = result
                    self.assertIn('https://fixture.invalid/' + ('boundary' if name == 'anchor_boundary' else 'api/edge'), endpoints)
                    if len(body) <= cap:
                        self.assertEqual(source, body.decode(), '未超限脚本必须无损保存')

    async def test_excerpt_limit_applies_across_blocks_with_invalid_utf8(self):
        # U+FFFD 会增加 UTF-8 存储字节；80 次命中之后的块仍必须计入原文哈希。
        blocks = [b'\xff' * (2 * 1024 * 1024)]
        for index in range(120):
            marker = f'fetch("/api/late/{index}")'.encode()
            blocks.append(marker + b'\xff' * (8192 - len(marker)))
        body = b''.join(blocks)
        first = await self._script_projection(body, (len(body),))
        second = await self._script_projection(body, (17, 4093, 65537))
        self.assertEqual(first, second)
        source, _, _ = first
        self.assertTrue(source.startswith('\ufffd' * (2 * 1024 * 1024)))
        self.assertGreater(len(source.encode()), MAX_SECRET_BYTES)
        self.assertEqual(source.count('fetch('), 80)

    def test_wildcard_scope_accepts_only_subdomains_for_redirects(self):
        from spiritscout.agents.scoped_assets import _within
        from spiritscout.core.models import Scope

        scope = Scope(allowed_domains=["*.example.com"])
        self.assertFalse(_within("https://example.com/", scope))
        self.assertTrue(_within("https://www.example.com/app.js", scope))

    async def test_js_role_follows_in_scope_redirect_before_parsing_scripts(self):
        from spiritscout.agents.js_reverse import JSReverseAgent
        from spiritscout.blackboard.store import Blackboard
        from spiritscout.core.audit import NullAuditLogger
        from spiritscout.core.models import Scope
        from spiritscout.policy.scope import ScopeGuard

        requested = []
        async def serve(reader, writer):
            request = await reader.readuntil(b'\r\n\r\n')
            path = request.split(b' ')[1].decode()
            requested.append(path)
            if path == '/':
                response = b'HTTP/1.1 302 Found\r\nLocation: /home/\r\nContent-Length: 0\r\nConnection: close\r\n\r\n'
            elif path == '/home/':
                body = b'<script src="/app.js"></script>'
                response = (b'HTTP/1.1 200 OK\r\nContent-Length: ' + str(len(body)).encode()
                            + b'\r\nConnection: close\r\n\r\n' + body)
            else:
                body = b'fetch("/api/user")'
                response = (b'HTTP/1.1 200 OK\r\nContent-Length: ' + str(len(body)).encode()
                            + b'\r\nConnection: close\r\n\r\n' + body)
            writer.write(response)
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(serve, '127.0.0.1', 0)
        base = f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}/'
        try:
            with tempfile.TemporaryDirectory() as root:
                bb = Blackboard(Path(root) / 'bb.db')
                try:
                    guard = ScopeGuard(Scope(allowed_urls=[base]))
                    ctx = SimpleNamespace(for_agent=lambda key: ctx, shared_cache=None,
                        policy=SimpleNamespace(guard=guard), builtin_ctx={'workspace_root': root},
                        blackboard=bb, audit=NullAuditLogger())
                    agent = JSReverseAgent(ctx, enable_llm_planning=False)
                    agent._llm_chat_json = AsyncMock(return_value={})
                    result = await agent.execute_step(
                        SimpleNamespace(target=base), None, None, {'action': 'analyze'})
                    self.assertTrue(result.ok, result.note)
                    self.assertEqual(requested, ['/', '/home/', '/app.js'])
                finally:
                    bb.close()
        finally:
            server.close()
            await server.wait_closed()

    async def test_large_script_uses_excerpt_window_and_does_not_block_other_scripts(self):
        from spiritscout.agents.js_reverse import JSReverseAgent
        from spiritscout.blackboard.store import Blackboard
        from spiritscout.core.audit import NullAuditLogger
        from spiritscout.core.models import BlackboardLayer, Scope
        from spiritscout.policy.scope import ScopeGuard

        large = b'x' * (2 * 1024 * 1024 + 4096) + b';fetch("/api/large")'
        bodies = {
            '/': b'<script src="/large.js"></script><script src="/small.js"></script>',
            '/large.js': large,
            '/small.js': b'axios.get("/api/small")',
        }
        async def serve(reader, writer):
            request = await reader.readuntil(b'\r\n\r\n')
            path = request.split(b' ')[1].decode()
            body = bodies[path]
            writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: ' + str(len(body)).encode()
                         + b'\r\nConnection: close\r\n\r\n' + body)
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(serve, '127.0.0.1', 0)
        base = f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}/'
        try:
            with tempfile.TemporaryDirectory() as root:
                bb = Blackboard(Path(root) / 'bb.db')
                try:
                    guard = ScopeGuard(Scope(allowed_urls=[base]))
                    ctx = SimpleNamespace(
                        for_agent=lambda key: ctx, shared_cache=None,
                        policy=SimpleNamespace(guard=guard),
                        builtin_ctx={'workspace_root': root}, blackboard=bb,
                        audit=NullAuditLogger(),
                    )
                    agent = JSReverseAgent(ctx, enable_llm_planning=False)
                    agent._llm_chat_json = AsyncMock(return_value={})

                    result = await agent.execute_step(
                        SimpleNamespace(target=base), None, None, {'action': 'analyze'})

                    self.assertTrue(result.ok, result.note)
                    self.assertIn('已分析 2 份脚本', result.note)
                    endpoints = {row['data']['value'] for row in bb.query(BlackboardLayer.ASSET)
                                 if row['data'].get('asset_type') == 'endpoint'}
                    self.assertIn(base + 'api/large', endpoints)
                    self.assertIn(base + 'api/small', endpoints)
                finally:
                    bb.close()
        finally:
            server.close()
            await server.wait_closed()

    async def test_js_role_reads_scoped_scripts_and_inline_source_map_without_fetching_sources(self):
        from spiritscout.agents.js_reverse import JSReverseAgent
        from spiritscout.blackboard.store import Blackboard
        from spiritscout.core.audit import NullAuditLogger
        from spiritscout.core.models import BlackboardLayer, Scope
        from spiritscout.policy.scope import ScopeGuard
        from spiritscout.tools.js_intel import js_source_read

        requested = []
        async def serve(reader, writer):
            request = await reader.readuntil(b'\r\n\r\n')
            path = request.split(b' ')[1].decode()
            requested.append(path)
            bodies = {'/': '<script src="/app.js"></script><script src="https://out-of-scope.invalid/script.js"></script>',
                      '/app.js': 'const apiKey="role-private-fixture";fetch("/api/user");\n//# sourceMappingURL=app.js.map',
                      '/app.js.map': json.dumps({'sources': ['https://out-of-scope.invalid/source.js'],
                          'sourcesContent': ['const accessToken="map-private-fixture";']})}
            body = bodies[path].encode()
            writer.write(b'HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: ' + str(len(body)).encode() + b'\r\nConnection: close\r\n\r\n' + body)
            await writer.drain()
            writer.close()
            await writer.wait_closed()
        server = await asyncio.start_server(serve, '127.0.0.1', 0)
        base = f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}/'
        try:
            with tempfile.TemporaryDirectory() as root:
                bb = Blackboard(Path(root) / 'bb.db')
                try:
                    guard = ScopeGuard(Scope(allowed_urls=[base]))
                    ctx = SimpleNamespace(for_agent=lambda key: ctx, shared_cache=None, policy=SimpleNamespace(guard=guard),
                        builtin_ctx={'workspace_root': root}, blackboard=bb, audit=NullAuditLogger())
                    agent = JSReverseAgent(ctx, enable_llm_planning=False)
                    agent._llm_chat_json = AsyncMock(side_effect=[{
                        'algorithm_summary': '静态观察到接口调用',
                        'hypotheses': [{'claim': '接口可能存在对象级权限边界', 'test_type': 'idor'}],
                        'unknowns': ['需要登录态验证'],
                    }, {}])
                    result = await agent.execute_step(SimpleNamespace(target=base), None, None, {'action': 'analyze'})
                    self.assertTrue(result.ok, result.note)
                    self.assertEqual(requested, ['/', '/app.js', '/app.js.map'])
                    self.assertEqual(bb.query(BlackboardLayer.JS_INTEL), [])
                    records = bb.query(BlackboardLayer.ASSET, limit=20)
                    self.assertEqual(len(records), 4)
                    by_value = {row['data']['value']: row for row in records}
                    script_url = base + 'app.js'
                    map_url = base + 'app.js.map'
                    endpoint_url = base + 'api/user'
                    self.assertEqual(set(by_value), {
                        script_url, endpoint_url, map_url, map_url + '#source-0',
                    })
                    script = by_value[script_url]['data']
                    endpoint = by_value[endpoint_url]['data']
                    source_map = by_value[map_url]['data']
                    inline = by_value[map_url + '#source-0']['data']
                    self.assertEqual(script['asset_type'], 'script')
                    self.assertEqual(endpoint['asset_type'], 'endpoint')
                    self.assertEqual(endpoint['attrs']['method'], 'GET')
                    self.assertEqual(source_map['attrs']['kind'], 'source_map')
                    self.assertEqual(inline['attrs']['kind'], 'source_map_source')
                    self.assertNotIn('hypotheses', script['attrs']['analysis'])

                    topology = bb.query(BlackboardLayer.TOPOLOGY, limit=20)
                    relations = [row['data'] for row in topology
                                 if row['data'].get('type') == 'asset_relation']
                    hypotheses = [row['data'] for row in topology
                                  if row['data'].get('kind') == 'exploration']
                    self.assertEqual(len(relations), 3)
                    self.assertEqual(len(hypotheses), 1)
                    refs = {value: f"asset:{row['record_id']}"
                            for value, row in by_value.items()}
                    self.assertEqual({(row['source_ref'], row['relation'], row['target_ref'])
                                      for row in relations}, {
                        (refs[script_url], 'exposes', refs[endpoint_url]),
                        (refs[script_url], 'exposes', refs[map_url]),
                        (refs[map_url], 'contains', refs[map_url + '#source-0']),
                    })
                    self.assertEqual(hypotheses[0]['node_type'], 'hypothesis')
                    self.assertEqual(hypotheses[0]['asset_refs'], [
                        f"{refs[script_url]}@{by_value[script_url]['version']}"
                    ])
                    self.assertIn('对象级权限边界', hypotheses[0]['text'])

                    public = json.dumps({'assets': records, 'topology': topology})
                    self.assertNotIn('role-private-fixture', public)
                    self.assertNotIn('map-private-fixture', public)
                    self.assertNotIn('接口可能存在对象级权限边界', json.dumps(records))
                    source = await js_source_read(script['attrs']['script_ref'], base,
                                                  guard=guard, workspace_root=root)
                    self.assertTrue(source.ok, source.error)
                    self.assertNotIn('role-private-fixture', source.stdout)
                    self.assertIn('/api/user', source.parsed['source'])
                finally:
                    bb.close()
        finally:
            server.close()
            await server.wait_closed()

    async def test_tool_injects_real_values_but_returns_and_saves_references(self):
        from urllib.parse import quote

        from spiritscout.core.models import Scope
        from spiritscout.policy.scope import ScopeGuard
        from spiritscout.tools.builtin import http_probe

        received = []
        async def serve(reader, writer):
            request = await reader.readuntil(b'\r\n\r\n')
            received.append(request)
            writer.write(b'HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: ' +
                         str(len(request)).encode() + b'\r\nConnection: close\r\n\r\n' + request)
            await writer.drain()
            writer.close()
            await writer.wait_closed()
        server = await asyncio.start_server(serve, '127.0.0.1', 0)
        base = f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}/'
        try:
            with tempfile.TemporaryDirectory() as root:
                value = 'fixture+key/value'
                ref = SessionSecrets(root).save(value, source=base, kind='token')['secret_ref']
                result = await http_probe(base, guard=ScopeGuard(Scope(allowed_urls=[base])), workspace_root=root,
                    secret_headers={'X-Key': ref, 'Authorization': {'secret_ref': ref, 'prefix': 'Bearer '}},
                    secret_cookies={'sid': ref}, secret_params={'signature': ref})
                self.assertTrue(result.ok, result.error)
                self.assertIn(value.encode(), received[0])
                self.assertIn(b'Authorization: Bearer ' + value.encode(), received[0])
                self.assertIn(quote(value, safe='').encode(), received[0])
                public = json.dumps(result.parsed) + result.stdout
                self.assertNotIn(value, public)
                self.assertNotIn(quote(value, safe=''), public)
                self.assertIn(ref, public)
                self.assertNotIn(value.encode(), Path(result.parsed['body_path']).read_bytes())
        finally:
            server.close()
            await server.wait_closed()
