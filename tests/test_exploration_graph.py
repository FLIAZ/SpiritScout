"""双图的持久记录、显式关系与并发更新边界。"""
import json
import tempfile
import unittest
from pathlib import Path

from spiritscout.blackboard import Blackboard
from spiritscout.blackboard.exchange import execute
from spiritscout.core.models import AgentType, BlackboardLayer
from spiritscout.gateway.world_state import snapshot
from spiritscout.web.process_graph import project_blackboard


class ExplorationGraphTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.bb = Blackboard(Path(self.tmp.name) / 'blackboard.db')
        self.addCleanup(self.bb.close)
        self.bb.write(BlackboardLayer.ASSET, 'login', {'asset_type': 'url', 'value': 'https://fixture.test/login'})

    def test_goal_mechanism_is_versioned_shared_and_checks_basis_without_promoting_claims(self):
        from spiritscout.blackboard.research import snapshot as research_snapshot

        model = {'objective': '确定归档结果的来源', 'controlled_inputs': ['作业描述'],
                 'privileged_subjects': ['归档服务'], 'transformations': ['格式转换'],
                 'trust_boundaries': ['提交者到处理者'], 'remaining_unknowns': ['哪个转换已完成'],
                 'capability_refs': ['asset:login@1']}
        goal = self.create(node_type='goal', text=model['objective'], mechanism=model)
        for i in range(12):
            self.create(node_type='attempt', text=f'中性观察{i}')
        self.assertEqual(snapshot(blackboard=self.bb, references=True)['research_models']['items'][0]['blackboard_ref'], goal)
        self.bb.write(BlackboardLayer.ASSET, 'login', {'value': '新版输入'})
        item = research_snapshot(self.bb)['items'][0]
        self.assertEqual(item['basis_changes'], [{'ref': 'asset:login@1', 'current_version': 2}])
        self.assertEqual(item['assessment'], 'model_reported')
        revised = self.call('exploration_write', {'record_id': goal['record_id'], 'version': goal['version'],
            'node_type': 'goal', 'text': model['objective'], 'state': 'running',
            'mechanism': {'remaining_unknowns': [], 'capability_refs': ['asset:login@2']}})
        self.assertTrue(revised['ok'], revised)
        saved = self.bb.read(BlackboardLayer.TOPOLOGY, goal['record_id'])['mechanism']
        self.assertEqual(saved['controlled_inputs'], ['作业描述'])
        self.assertEqual(research_snapshot(self.bb)['items'][0]['basis_changes'], [])
        self.assertFalse(self.call('exploration_write', {'node_type': 'attempt', 'text': '错误归属',
            'state': 'running', 'mechanism': model})['ok'])
        self.assertFalse(self.call('exploration_write', {'node_type': 'goal', 'text': '错误结构',
            'state': 'running', 'mechanism': {'unknown': '不可静默忽略'}})['ok'])
        current = self.bb.read_versioned(BlackboardLayer.TOPOLOGY, goal['record_id'])
        self.assertFalse(self.call('exploration_write', {'record_id': goal['record_id'], 'version': current[1],
            'node_type': 'attempt', 'text': '错误类型迁移', 'state': 'running'})['ok'])
        self.assertTrue(self.call('exploration_write', {'record_id': goal['record_id'], 'version': current[1],
            'node_type': 'goal', 'text': model['objective'], 'state': 'closed'})['ok'])
        self.assertEqual(research_snapshot(self.bb)['items'], [])
        self.assertEqual(self.bb.read(BlackboardLayer.TOPOLOGY, goal['record_id'])['mechanism'], saved)

    def call(self, name: str, args: dict, role: AgentType = AgentType.CTF_WEB) -> dict:
        return execute(self.bb, name, args, actor='fixture', agent_type=role, source={'task_id': 'task-a'})

    def create(self, **kwargs) -> dict:
        result = self.call('exploration_write', {'node_type': 'hypothesis', 'text': '核对权限边界',
                          'state': 'open', 'asset_refs': ['asset:login'], **kwargs})
        self.assertTrue(result['ok'], result)
        return result['blackboard_ref']

    def test_linked_graphs_keep_hypotheses_out_of_facts_and_survive_reopen(self) -> None:
        parent = self.create()
        attempt = self.create(node_type='attempt', text='普通账号访问管理端点',
                              parent_refs=[f'topology:{parent["record_id"]}@1'])
        related_assets = self.call('graph_read', {'graph': 'assets', 'related_ref': f'topology:{attempt["record_id"]}'})
        self.assertEqual(related_assets['items'][0]['blackboard_ref']['record_id'], 'login')
        self.assertTrue(self.call('blackboard_write', {'text': '返回 403', 'evidence_refs': ['response-1'],
            'exploration_refs': [f'topology:{attempt["record_id"]}'], 'asset_refs': ['asset:login']})['ok'])
        reopened = Blackboard(Path(self.tmp.name) / 'blackboard.db', readonly=True)
        self.addCleanup(reopened.close)
        graph = project_blackboard(reopened)
        self.assertEqual(sum(n['kind'] == 'exploration' for n in graph['nodes']), 2)
        self.assertEqual(sum(n['kind'] == 'finding' for n in graph['nodes']), 2)
        self.assertEqual({edge['kind'] for edge in graph['edges']}, {'anchor', 'derives', 'produces'})
        self.assertEqual(len(graph['edges']), 5)

    def test_versions_failed_branches_and_readonly_roles(self) -> None:
        ref = self.create()
        update = {'record_id': ref['record_id'], 'version': 1, 'node_type': 'hypothesis',
                  'text': '核对权限边界', 'state': 'refuted', 'reason': '普通成员被拒绝'}
        self.assertTrue(self.call('exploration_write', update)['ok'])
        self.assertFalse(self.call('exploration_write', update)['ok'])
        read = self.call('blackboard_read', {**ref, 'version': 2})
        self.assertEqual(json.loads(read['content'])['asset_refs'], ['asset:login'])
        failed = self.call('graph_read', {'graph': 'exploration', 'state': 'refuted', 'related_ref': 'asset:login'})
        self.assertEqual(failed['total'], 1)
        self.assertFalse(self.call('exploration_write', {**update, 'version': 2, 'reason': ''})['ok'])
        for role in (AgentType.REPORT, AgentType.VERIFIER):
            self.assertFalse(self.call('exploration_write', {**update, 'version': 2}, role)['ok'])
            self.assertTrue(self.call('graph_read', {'graph': 'exploration'}, role)['ok'])
        self.assertEqual(self.bb.read_versioned(BlackboardLayer.TOPOLOGY, ref['record_id'])[1], 2)

    def test_goal_criteria_and_inconclusive_attempt_survive_revisions_without_closing_parent(self) -> None:
        goal = self.create(node_type='goal', text='生成可重放的转换结果',
                           criteria={'success': '独立环境重放得到相同输出', 'conditions': '给定样本版本'})
        hypothesis = self.create(text='转换可能依赖字符编码',
                                 parent_refs=[f'topology:{goal["record_id"]}'])
        attempt = self.create(node_type='attempt', text='比较两个编码的结果', state='blocked',
            reason='控制样本未完成转换', parent_refs=[f'topology:{hypothesis["record_id"]}'],
            criteria={'validity': 'invalid', 'outcome': 'inconclusive',
                      'conditions': '控制样本运行失败', 'expected_signal': '输出出现可比较差异'})
        old = self.bb.read_versioned(BlackboardLayer.TOPOLOGY, attempt['record_id'])
        bad = self.call('exploration_write', {'record_id': attempt['record_id'], 'version': old[1],
            'node_type': 'attempt', 'text': old[0]['text'], 'state': 'refuted', 'reason': '未见差异'})
        self.assertFalse(bad['ok'])
        self.assertEqual(self.bb.read_versioned(BlackboardLayer.TOPOLOGY, attempt['record_id']), old)
        # 修复对照后复用稳定节点，替换本次实验判据；父目标与假设的状态由模型独立修订。
        updated = self.call('exploration_write', {'record_id': attempt['record_id'], 'version': old[1],
            'node_type': 'attempt', 'text': old[0]['text'], 'state': 'supported',
            'criteria': {'validity': 'valid', 'outcome': 'supporting', 'conditions': '两组控制样本均成功'},
            'evidence_refs': ['execution:comparison']})
        self.assertTrue(updated['ok'], updated)
        self.assertEqual(self.bb.read(BlackboardLayer.TOPOLOGY, hypothesis['record_id'])['state'], 'open')
        reopened = Blackboard(Path(self.tmp.name) / 'blackboard.db', readonly=True)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.read(BlackboardLayer.TOPOLOGY, goal['record_id'])['criteria']['success'],
                         '独立环境重放得到相同输出')
        self.assertEqual(reopened.read(BlackboardLayer.TOPOLOGY, attempt['record_id'])['criteria']['validity'], 'valid')

    def test_invalid_experiment_metadata_is_rejected_without_writing(self) -> None:
        invalid = [
            {'validity': 'unknown', 'outcome': 'refuting'},
            {'validity': 'invalid', 'outcome': 'supporting'},
            {'outcome': 'refuting'}, {'validity': []}, {'conditions': 123},
            {'success': 'x' * 2001}, {'unexpected': 'field'}, [],
        ]
        for value in invalid:
            with self.subTest(criteria=value):
                self.assertFalse(self.call('exploration_write', {'node_type': 'attempt', 'text': '对照',
                    'state': 'running', 'criteria': value})['ok'])
        self.assertFalse(self.call('exploration_write', {'node_type': 'hypothesis', 'text': '解释',
            'state': 'open', 'criteria': {'validity': 'valid'}})['ok'])
        self.assertEqual(self.call('graph_read', {'graph': 'exploration'})['total'], 0)

    def test_closed_hypothesis_reopens_only_with_explicit_reason_and_changed_evidence(self) -> None:
        from spiritscout.blackboard.hypotheses import (
            resolve,
            summary,
            transition,
            upsert,
        )

        for terminal in ('refuted', 'exhausted'):
            with self.subTest(state=terminal):
                proposal = {'claim': f'编码差异 {terminal}', 'subject': 'fixture', 'test_type': 'encoding',
                            'evidence_refs': ['asset:login@1'], 'actor': 'fixture', 'agent_type': AgentType.CTF_MISC}
                initial = upsert(self.bb, **proposal)
                closed = transition(self.bb, initial['hypothesis_ref'], state=terminal, reason='当前样本无信号',
                    outcome='counter_signal', evidence_refs=['asset:login@2'], actor='fixture', agent_type=AgentType.CTF_MISC)
                if terminal == 'refuted':
                    legacy, version = resolve(self.bb, closed['hypothesis_ref'])[1:]
                    legacy.pop('closure_evidence_refs')
                    legacy['criteria'] = {'conditions': '原样本版本'}
                    self.bb.write(BlackboardLayer.TOPOLOGY, initial['hypothesis_id'], legacy,
                                  agent_type=AgentType.CTF_MISC, updated_by='fixture', expected_version=version)
                for refs in ([], ['asset:login@1'], ['asset:login@2']):
                    with self.assertRaises(ValueError):
                        upsert(self.bb, **{**proposal, 'evidence_refs': refs}, revalidate_reason='重新考虑')
                # 新观察本身不自动改判；随后明确解释条件变化才重新进入活动队列。
                observed = upsert(self.bb, **{**proposal, 'evidence_refs': ['asset:login@3']})
                self.assertEqual(observed['state'], terminal)
                reopened = upsert(self.bb, **{**proposal, 'evidence_refs': ['asset:login@3']},
                                  revalidate_reason='样本版本发生变化，需要重新区分编码影响')
                self.assertEqual(reopened['hypothesis_id'], initial['hypothesis_id'])
                self.assertEqual(reopened['state'], 'investigating')
                self.assertEqual([a['outcome'] for a in reopened['attempts']], ['counter_signal', 'revalidation'])
                self.assertEqual(reopened['evidence_refs'], ['asset:login@3'])
                self.assertIn(reopened['hypothesis_ref'], [item['hypothesis_ref'] for item in summary(self.bb)['active']])
                self.assertGreater(resolve(self.bb, closed['hypothesis_ref'])[2], 2)
                if terminal == 'refuted':
                    self.assertEqual(reopened['criteria'], {'conditions': '原样本版本'})
                # 引用目录已满也不能丢掉重开依据；历史原文仍在版本记录内。
                filled = upsert(self.bb, **{**proposal, 'claim': f'多证据 {terminal}',
                                           'evidence_refs': [f'old-{i}' for i in range(32)]})
                transition(self.bb, filled['hypothesis_ref'], state=terminal, reason='原对照无信号',
                           actor='fixture', agent_type=AgentType.CTF_MISC)
                new = upsert(self.bb, **{**proposal, 'claim': f'多证据 {terminal}', 'evidence_refs': ['new-proof']},
                             revalidate_reason='新增控制样本改变判断')
                self.assertEqual(new['state'], 'investigating')
                self.assertIn('new-proof', new['evidence_refs'])
                # 已交付的新支持信号直接修订旧否定，不要求再开一轮先声明“重开”。
                support = upsert(self.bb, **{**proposal, 'claim': f'新支持 {terminal}',
                                             'evidence_refs': [f'closed-{i}' for i in range(32)]})
                closed_support = transition(self.bb, support['hypothesis_ref'], state=terminal,
                    reason='旧样本无支持信号', actor='fixture', agent_type=AgentType.CTF_MISC)
                with self.assertRaises(ValueError):
                    transition(self.bb, closed_support['hypothesis_ref'], state='supported', outcome='supporting_signal',
                        evidence_refs=support['evidence_refs'], reason='重复旧依据', actor='fixture', agent_type=AgentType.CTF_MISC)
                revised_support = transition(self.bb, closed_support['hypothesis_ref'], state='supported', outcome='supporting_signal',
                    evidence_refs=['asset:login@4'], reason='新实验出现实际支持信号', actor='fixture', agent_type=AgentType.CTF_MISC)
                self.assertEqual(revised_support['state'], 'supported')
                self.assertEqual(len(revised_support['attempts']), 2)
                self.assertIn('asset:login@4', revised_support['evidence_refs'])

    def test_bad_references_do_not_write_nodes_and_asset_directory_supports_legacy_ctf(self) -> None:
        for field, value in [('asset_refs', ['asset:missing']), ('parent_refs', ['asset:login']),
                             ('asset_refs', ['asset:login@99']), ('evidence_refs', 'not-an-array')]:
            result = self.call('exploration_write', {'node_type': 'goal', 'text': '目标', 'state': 'open', field: value})
            self.assertFalse(result['ok'], result)
        self.assertEqual(self.call('graph_read', {'graph': 'exploration'})['total'], 0)
        self.bb.write(BlackboardLayer.TOPOLOGY, 'ctf-url', {'kind': 'finding', 'type': 'asset',
                      'text': 'https://fixture.test/api'})
        assets = self.call('graph_read', {'graph': 'assets', 'limit': 1})
        self.assertEqual(assets['total'], 2)
        self.assertTrue(assets['has_more'])
        self.create(asset_refs=['topology:ctf-url'])
        self.assertFalse(self.call('graph_read', {'graph': 'exploration', 'offset': -1})['ok'])

    def test_world_state_has_bounded_directory_without_hypothesis_as_fact(self) -> None:
        for i in range(10):
            self.create(text=f'假设 {i}')
        state = snapshot(blackboard=self.bb, references=True)
        self.assertEqual(len(state['exploration_graph']['items']), 8)
        self.assertTrue(state['exploration_graph']['truncated'])
        self.assertNotIn('shared_facts', state)

    def test_shared_fact_keeps_links_to_multiple_attempts(self) -> None:
        first = self.create(node_type='attempt')
        second = self.create(node_type='attempt')
        args = {'text': '可复用观察', 'evidence_refs': ['response-a']}
        one = self.call('blackboard_write', {**args, 'exploration_refs': [f'topology:{first["record_id"]}']})
        two = self.call('blackboard_write', {**args, 'exploration_refs': [f'topology:{second["record_id"]}']})
        self.assertEqual(one['blackboard_ref']['record_id'], two['blackboard_ref']['record_id'])
        record = self.bb.read(BlackboardLayer.TOPOLOGY, two['blackboard_ref']['record_id'])
        self.assertEqual(record['exploration_refs'], [f'topology:{first["record_id"]}', f'topology:{second["record_id"]}'])

    def test_asset_relationships_are_traceable_and_readable_in_both_directions(self) -> None:
        self.bb.write(BlackboardLayer.ASSET, 'api', {'asset_type': 'endpoint', 'value': 'https://fixture.test/api'})
        args = {'source_ref': 'asset:login', 'target_ref': 'asset:api', 'relation': 'exposes',
                'evidence_refs': ['response-fixture']}
        first = self.call('asset_link', args)
        self.assertTrue(first['ok'], first)
        self.assertEqual(first['evidence_state'], 'unverified')
        self.assertEqual(first, self.call('asset_link', args))
        for reference, neighbor in [('asset:login', 'api'), ('asset:api', 'login')]:
            page = self.call('graph_read', {'graph': 'assets', 'related_ref': reference, 'limit': 1})
            self.assertEqual(page['items'][0]['blackboard_ref']['record_id'], neighbor)
            self.assertEqual(page['relations'][0]['relation'], 'exposes')
        graph = project_blackboard(self.bb)
        edge = next(edge for edge in graph['edges'] if edge['kind'] == 'exposes')
        self.assertEqual(edge['record_id'], first['blackboard_ref']['record_id'])
        self.assertEqual(edge['source'], '__process_bb:asset:login')
        self.assertEqual(edge['target'], '__process_bb:asset:api')
        self.assertEqual(edge['evidence_state'], 'unverified')
        for role in (AgentType.REPORT, AgentType.VERIFIER):
            self.assertFalse(self.call('asset_link', args, role)['ok'])
        for invalid in ({'target_ref': 'asset:missing'}, {'target_ref': 'asset:login'}, {'evidence_refs': []}):
            self.assertFalse(self.call('asset_link', {**args, **invalid})['ok'])

    def test_asset_relationship_results_have_separate_pagination(self) -> None:
        self.bb.write(BlackboardLayer.ASSET, 'api', {'value': 'https://fixture.test/api'})
        for relation in ('contains', 'exposes'):
            self.assertTrue(self.call('asset_link', {'source_ref': 'asset:login', 'target_ref': 'asset:api',
                'relation': relation, 'evidence_refs': ['response-fixture']})['ok'])
        page = self.call('graph_read', {'graph': 'assets', 'limit': 1})
        self.assertEqual(page['relations_total'], 2)
        self.assertEqual(len(page['relations']), 1)
        self.assertTrue(page['relations_has_more'])
        next_page = self.call('graph_read', {'graph': 'assets', 'limit': 1, 'relation_offset': page['next_relation_offset']})
        self.assertNotEqual(page['relations'][0]['relation'], next_page['relations'][0]['relation'])
        self.assertFalse(next_page['relations_has_more'])


class ExplorationDecisionTests(unittest.IsolatedAsyncioTestCase):
    async def test_json_planner_can_write_then_query_exploration(self) -> None:
        from types import SimpleNamespace

        from spiritscout.gateway.context import DecisionMemory
        from spiritscout.gateway.gateway import ChatResponse, chat_decision

        with tempfile.TemporaryDirectory() as tmp:
            bb = Blackboard(Path(tmp) / 'blackboard.db')
            self.addCleanup(bb.close)
            memory = DecisionMemory()
            memory.blackboard, memory.agent_type = bb, AgentType.MASTER
            calls = []

            async def chat(messages, **kwargs):
                calls.append(messages)
                self.assertIn('exploration_write', messages[0]['content'])
                if len(calls) == 1:
                    result = {'skill_requests': [{'name': 'exploration_write', 'arguments': {
                        'node_type': 'goal', 'text': '验证访问边界', 'state': 'open'}}]}
                elif len(calls) == 2:
                    result = {'skill_requests': [{'name': 'graph_read', 'arguments': {'graph': 'exploration'}}]}
                else:
                    result = {'done': True}
                return ChatResponse(content=json.dumps(result), model='fixture', prompt_tokens=1,
                                    completion_tokens=1, cost_usd=0, latency_ms=0)

            response = await chat_decision(SimpleNamespace(chat=chat), [
                {'role': 'system', 'content': '根据探索图规划'}, {'role': 'user', 'content': '{}'}],
                memory=memory, response_format='json')
            self.assertTrue(json.loads(response.content)['done'])
            self.assertEqual(len(calls), 3)
            self.assertEqual(bb.count(BlackboardLayer.TOPOLOGY), 1)
