"""覆盖投影不推断身份、不把尝试或陈旧引用升级为已验证。"""
from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from spiritscout.blackboard import Blackboard
from spiritscout.blackboard.coverage import snapshot
from spiritscout.blackboard.exploration import execute
from spiritscout.core.models import AgentType, BlackboardLayer
from spiritscout.web.coverage import read_coverage, read_evidence


class CoverageTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.bb = Blackboard(self.root / 'bb.db')
        self.addCleanup(self.bb.close)
        for key in ('orders', 'login'):
            self.bb.write(BlackboardLayer.ASSET, key, {'value': '/api/' + key}, updated_by='recon')

    def explore(self, **changes) -> dict:
        return execute(self.bb, 'exploration_write', {'node_type': 'attempt', 'text': '比较订单权限',
            'state': 'supported', 'identity': 'member-a', 'test_type': '对象级权限',
            'asset_refs': ['asset:orders'], **changes}, actor='tester')

    def endpoint(self):
        self.bb.write(BlackboardLayer.ASSET, 'orders', {
            'asset_type': 'endpoint', 'value': 'https://example.com/api/orders',
            'attrs': {'method': 'GET', 'source': 'js_static'}}, updated_by='js-reverse')

    def traffic(self, *, identity='member-a', complete=True):
        from spiritscout.tools.invocation import ExecutionScope, current_execution_scope
        from spiritscout.traffic.recorder import record_http, summary

        request = httpx.Request('GET', 'https://example.com/api/orders')
        response = httpx.Response(200, request=request, json={'id': 1})
        token = current_execution_scope.set(ExecutionScope(identity_id=identity, task_id='test-orders'))
        try:
            asyncio.run(record_http(str(self.root), request, response, started=time.perf_counter(),
                                    content=response.content, complete=complete))
        finally:
            current_execution_scope.reset(token)
        return f"traffic:{summary(self.root)['total']}"

    def test_api_discovery_and_hypothesis_do_not_count_as_attempts(self):
        from spiritscout.agents.master.agent import MasterAgent
        from spiritscout.core.models import RunMode

        self.endpoint()
        self.explore(node_type='hypothesis')
        summary = snapshot(self.bb)
        self.assertEqual(summary['counts']['endpoints'], 1)
        self.assertEqual(summary['counts']['attempts'], 0)
        self.assertEqual(summary['counts']['without_attempts'], 1)
        self.assertEqual(summary, read_coverage(self.root)['api_coverage'])
        master = object.__new__(MasterAgent)
        master.ctx = SimpleNamespace(policy=SimpleNamespace(mode=RunMode.SRC), blackboard=self.bb)
        self.assertEqual(master._world_state()['api_coverage'], summary)
        master.ctx.policy.mode = RunMode.CTF
        self.assertNotIn('api_coverage', master._world_state())

    def test_api_coverage_requires_validity_complete_evidence_and_matching_identity(self):
        self.endpoint()
        evidence = self.traffic()
        self.explore(evidence_refs=[evidence], criteria={'validity': 'valid', 'outcome': 'supporting'})
        valid = snapshot(self.bb)
        self.assertEqual(valid['counts']['valid_attempts'], 1)
        self.assertEqual(valid['counts']['identity_bound_attempts'], 1)
        self.assertEqual(valid['counts']['endpoints_with_valid_attempts'], 1)
        self.assertEqual(read_evidence(self.root, evidence)['identity_id'], 'member-a')
        self.assertNotIn('response_body', read_evidence(self.root, evidence))
        self.explore(identity='member-b', evidence_refs=[evidence],
                     criteria={'validity': 'valid', 'outcome': 'supporting'})
        mismatch = snapshot(self.bb)
        self.assertEqual(mismatch['counts']['valid_attempts'], 1)
        self.assertEqual(mismatch['counts']['identity_mismatch'], 1)
        self.assertNotEqual(valid['revision'], mismatch['revision'])

    def test_incomplete_or_missing_request_evidence_cannot_complete_api_experiment(self):
        self.endpoint()
        evidence = self.traffic(complete=False)
        self.explore(evidence_refs=[evidence], criteria={'validity': 'valid', 'outcome': 'supporting'})
        self.explore(evidence_refs=['traffic:99'], state='blocked', reason='没有完整基线')
        summary = snapshot(self.bb)
        self.assertEqual(summary['counts']['valid_attempts'], 0)
        self.assertEqual(summary['counts']['inconclusive'], 1)
        self.assertEqual(summary['counts']['blocked'], 1)
        self.assertEqual(read_evidence(self.root, 'traffic:99')['state'], 'missing')
        complete = self.traffic()
        self.explore(evidence_refs=[evidence, complete], criteria={'validity': 'valid', 'outcome': 'supporting'})
        self.assertEqual(snapshot(self.bb)['counts']['valid_attempts'], 0,
                         '成功的另一请求不能掩盖当前实验中不完整的证据')

    def test_explicit_two_identity_comparison_keeps_both_execution_identities(self):
        self.endpoint()
        first = self.traffic(identity='member-a')
        second = self.traffic(identity='member-b')
        self.explore(state='closed', evidence_refs=[first, second],
                     criteria={'validity': 'valid', 'outcome': 'inconclusive'})
        summary = snapshot(self.bb)
        self.assertEqual(summary['counts']['identity_mismatch'], 0)
        self.assertEqual(summary['counts']['valid_attempts'], 1)
        self.assertEqual(summary['counts']['inconclusive'], 1)
        self.assertEqual(summary['attempt_samples'][0]['observed_identities'], ['member-a', 'member-b'])

    def test_api_revision_ignores_display_time_and_tracks_partial_script(self):
        self.endpoint()
        before = snapshot(self.bb)
        with self.bb.transaction() as conn:
            conn.execute("UPDATE bb_records SET updated_at='2099-01-01' WHERE record_id='orders'")
        self.assertEqual(snapshot(self.bb)['revision'], before['revision'])
        self.bb.write(BlackboardLayer.ASSET, 'script', {'asset_type': 'script', 'value': '/app.js',
            'attrs': {'static_analysis': {'partial': True, 'unresolved_calls': 2}}}, updated_by='js-reverse')
        after = snapshot(self.bb)
        self.assertEqual(after['counts']['partial_scripts'], 1)
        self.assertNotEqual(after['revision'], before['revision'])

    def test_legacy_invalid_refutation_is_not_presented_as_negative_evidence(self):
        self.bb.write(BlackboardLayer.TOPOLOGY, 'legacy-attempt', {
            'kind': 'exploration', 'node_type': 'attempt', 'state': 'refuted', 'asset_refs': ['asset:orders'],
            'criteria': {'validity': 'invalid'}, 'text': '失败请求不能反驳假设'}, updated_by='legacy')
        row = next(r for r in read_coverage(self.root)['items'] if 'legacy-attempt' in r['ref'])
        self.assertEqual(row['status'], 'pending')

    def test_unknown_dimensions_and_supported_are_not_verified(self) -> None:
        self.explore(evidence_refs=['missing-execution'])
        page = read_coverage(self.root)
        self.assertEqual(page['counts'], {'untested': 1, 'pending': 1})
        row = next(r for r in page['items'] if r['identity'])
        self.assertEqual(row['evidence_missing'], 1)
        unknown = next(r for r in page['items'] if not r['identity'])
        self.assertEqual(unknown['test_type'], '')
        self.assertEqual(read_coverage(self.root, identity='member-a', query='权限')['total'], 1)

    def test_asset_detail_uses_exact_reference_and_only_explicit_test_records(self) -> None:
        self.explore(evidence_refs=['missing-execution'])
        self.bb.write(BlackboardLayer.ASSET, 'orders-other', {'value': '/api/orders/export'}, updated_by='recon')
        self.explore(asset_refs=['asset:orders-other'], identity='member-b')
        self.assertEqual(read_coverage(self.root, asset_ref='asset:login', include_unattempted=False)['total'], 0)
        page = read_coverage(self.root, asset_ref='asset:orders@1', include_unattempted=False)
        self.assertEqual(page['total'], 1)
        self.assertEqual(page['items'][0]['asset'], '/api/orders')
        self.assertEqual(page['identities'], ['member-a'])
        self.assertEqual(page['counts'], {'pending': 1})
        all_tests = read_coverage(self.root, include_unattempted=False)
        self.assertEqual(all_tests['total'], 2)
        self.assertEqual(read_coverage(self.root)['total'], 3, '旧接口继续保留未关联资产投影')

    def test_explicit_independent_confirmation_and_changed_version(self) -> None:
        data = {'title': '订单权限', 'status': 'accepted', 'poc_verified': True,
                'verification': {'verdict': 'confirmed'}}
        self.bb.write(BlackboardLayer.VULN, 'v1', data, updated_by='verifier', agent_type=AgentType.VERIFIER)
        self.explore(evidence_refs=['vuln:v1@1'])
        self.explore(identity='member-b', evidence_refs=['missing'])
        self.assertEqual(read_coverage(self.root, status='confirmed')['total'], 1)
        # 同资产另一个身份不能继承前一账号结论。
        self.assertEqual(read_coverage(self.root, identity='member-b')['items'][0]['status'], 'pending')
        self.bb.write(BlackboardLayer.VULN, 'v1', {**data, 'status': 'inconclusive'}, updated_by='verifier', agent_type=AgentType.VERIFIER)
        self.assertEqual(read_coverage(self.root, status='confirmed')['total'], 0)
        self.assertEqual(read_evidence(self.root, 'vuln:v1@1')['state'], 'changed')

    def test_agent_claim_alone_is_not_independent_verification(self) -> None:
        self.bb.write(BlackboardLayer.VULN, 'claim', {'status': 'accepted', 'verification': {'verdict': 'confirmed'}}, updated_by='master')
        self.explore(evidence_refs=['vuln:claim'])
        self.assertEqual(read_coverage(self.root, status='confirmed')['total'], 0)

    def test_evidence_file_boundary_and_credential_private(self) -> None:
        self.bb.write(BlackboardLayer.CREDENTIAL, 'private', {'password': 'not-public'}, updated_by='master')
        self.assertEqual(read_evidence(self.root, 'credential:private')['state'], 'restricted')
        folder = self.root / 'artifacts'
        folder.mkdir()
        (folder / 'response.txt').write_text('HTTP/1.1 403 Forbidden')
        (folder / 'link').symlink_to(self.root / 'bb.db')
        self.assertEqual(read_evidence(self.root, 'artifacts/response.txt')['kind'], 'file')
        self.assertFalse(read_evidence(self.root, 'artifacts/link')['resolved'])
        self.assertFalse(read_evidence(self.root, '../bb.db')['resolved'])

    def test_dimensions_survive_update_and_truncation_is_explicit(self) -> None:
        ref = self.explore()['blackboard_ref']
        execute(self.bb, 'exploration_write', {'record_id': ref['record_id'], 'version': ref['version'],
            'node_type': 'attempt', 'text': '等待另一个身份', 'state': 'blocked', 'reason': '缺少管理员账号'}, actor='tester')
        row = read_coverage(self.root, status='blocked')['items'][0]
        self.assertEqual(row['identity'], 'member-a')
        self.assertEqual(row['test_type'], '对象级权限')
        with patch('spiritscout.web.coverage._LIMIT', 1):
            self.assertTrue(read_coverage(self.root)['truncated'])
        with self.assertRaises(ValueError):
            self.explore(identity=['not-text'])


if __name__ == '__main__':
    unittest.main()
