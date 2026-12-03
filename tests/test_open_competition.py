"""开放赛制：自定义名称与规则不触发固定赛制分支或执行模板。"""
from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from spiritscout.agents.master.agent import MasterAgent
from spiritscout.agents.master.dag import TaskDAG
from spiritscout.competition.rules import CompetitionRules
from spiritscout.core.audit import NullAuditLogger
from spiritscout.core.models import AgentType, RunMode
from spiritscout.launch import LaunchRequest, prepare_launch
from spiritscout.modes.assembler import ModeAssembler


class OpenCompetitionTests(unittest.IsolatedAsyncioTestCase):
    def test_mission_does_not_force_a_known_contest(self) -> None:
        text = '创新混合赛制：含 AWD 服务保活、靶场题与协作取证，最终提交证据包。'
        plan = prepare_launch(LaunchRequest(mode=RunMode.COMPETITION, mission=text))
        self.assertEqual(plan.rules.contest_type.value, 'adaptive')
        self.assertEqual(plan.rules.raw['rules_text'], text)
        self.assertFalse(plan.needs_mode_routing)

    def test_custom_yaml_preserves_unrecognized_rule_fields(self) -> None:
        plan = prepare_launch(LaunchRequest(mode=RunMode.COMPETITION, rules_yaml='''
contest_type: 协作取证-vNext
scoring:
  evidence_chain: 50
  service_uptime: 50
stages: [协作取证, 维持服务, 提交证据]
'''))
        self.assertEqual(plan.rules.contest_type.value, '协作取证-vNext')
        self.assertEqual(plan.rules.raw['scoring']['service_uptime'], 50)
        self.assertEqual(plan.rules.raw['stages'][-1], '提交证据')

    def test_src_role_pool_no_longer_collects_assets(self) -> None:
        ctx = SimpleNamespace(shared_cache=None)
        ctx.for_agent = lambda role: ctx
        assembly = ModeAssembler(ctx, enable_llm_planning=True).assemble(RunMode.SRC)
        self.assertNotIn(AgentType.RECON, assembly.agents)
        self.assertNotIn('TA0043', assembly.tactic_map)
        self.assertNotIn(AgentType.PORT_SCAN, assembly.agents)
        self.assertNotIn('TA0007', assembly.tactic_map)
        self.assertIn(AgentType.HOST_VULN, assembly.agents)
        self.assertIn(AgentType.WEB_VULN, assembly.agents)
        self.assertIn(AgentType.BUSINESS_CONTEXT, assembly.agents)

    def test_all_contest_labels_get_same_capabilities_and_model_planner(self) -> None:
        ctx = SimpleNamespace(shared_cache=None)
        ctx.for_agent = lambda role: ctx
        assembler = ModeAssembler(ctx, enable_llm_planning=True)
        # 复用真实装配分支，角色实例用无副作用对象替代。
        def src() -> SimpleNamespace:
            return SimpleNamespace(mode=RunMode.SRC,
                agents={AgentType.RECON: object(), AgentType.BUSINESS_CONTEXT: object()},
                plan_provider=None)

        def ctf(*args, **kwargs) -> SimpleNamespace:
            return SimpleNamespace(agents={AgentType.CTF_WEB: object()}, plan_provider=Mock())

        with patch.object(assembler, '_assemble_src', side_effect=src), \
             patch.object(assembler, '_assemble_ctf', side_effect=ctf):
            for label in ('adaptive', 'jeopardy', 'awd', 'range', '自创赛制-v3'):
                rules = CompetitionRules.from_dict({'contest_type': label, 'custom_goal': 'evidence'})
                assembly = assembler.assemble(RunMode.COMPETITION,
                    challenges=[{'id': 'stage-1'}], rules=rules)
                self.assertIsNone(assembly.plan_provider)
                self.assertIn(AgentType.RECON, assembly.agents)
                self.assertIn(AgentType.CTF_WEB, assembly.agents)
                self.assertIn(AgentType.PORT_SCAN, assembly.agents)
                self.assertEqual(assembly.tactic_map["TA0007"][0], AgentType.PORT_SCAN)
                self.assertEqual(assembly.competition_context['rules']['custom_goal'], 'evidence')
                self.assertEqual(assembly.competition_context['challenges'][0]['id'], 'stage-1')

    def test_competition_does_not_insert_fixed_business_phase(self) -> None:
        master = object.__new__(MasterAgent)
        master.ctx = SimpleNamespace(extra={'mode_prompt': '开放赛制'})
        nodes = [{'tactic': 'CTF-WEB', 'title': '赛方目标', 'depends_on': []}]
        self.assertEqual(master._ensure_business_gate(nodes), nodes)

    async def test_unavailable_planning_does_not_fall_back_to_src_template(self) -> None:
        master = object.__new__(MasterAgent)
        master.agent_id = 'master-test'
        master.ctx = SimpleNamespace(audit=NullAuditLogger(), pause_gate=None,
            enable_llm_planning=True, plan_override=None,
            blackboard=SimpleNamespace(read=lambda *_: None),
            extra={'mode_prompt': '开放赛制'}, tactic_map={}, agents={})
        master._llm_plan = AsyncMock(return_value=None)
        master._rule_plan = Mock(side_effect=AssertionError('不应套用固定 SRC 流程'))
        master._record_plan_result = Mock()
        master._write_dag_snapshot = Mock()
        result = await master._meta_plan({'dag': TaskDAG().to_dict(),
                                         'round_no': 0, 'target': 'contest'})
        self.assertEqual(result['tasks_dispatched'], [])
        self.assertEqual(result['plan_source'], 'unavailable')


class RuntimeCatalogTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path

        from spiritscout.blackboard import Blackboard
        from spiritscout.competition import catalog
        from spiritscout.tools.journal import ExecutionJournal
        from spiritscout.tools.spec import ToolResult

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bb = Blackboard(self.root / 'bb.db')
        self.addCleanup(self.bb.close)
        self.journal = ExecutionJournal(self.bb, self.root, 'catalog-test')
        self.journal.begin('list-evidence', 'sandbox_exec', 'list', 'safe')
        self.journal.transition('list-evidence', 'succeeded', result=ToolResult(tool='sandbox_exec', ok=True))
        catalog.initialize(self.bb)

    def ingest(self, payload, *, items_path='', fields=None, **options):
        import json

        from spiritscout.competition import catalog

        source = self.root / 'observed.json'
        source.write_text(json.dumps(payload))
        args = {'action': 'import', 'source_file': source.name, 'items_path': items_path,
                'fields': fields or {'id': 'key', 'title': 'label'},
                'base_version': catalog.header(self.bb).get('version', 0),
                'evidence_refs': ['list-evidence'], **options}
        return catalog.execute(self.bb, args, actor='fixture')

    def test_unrelated_platform_shapes_use_explicit_mapping_and_preserve_endpoint_lists(self):
        from spiritscout.competition import catalog

        for payload, items_path, fields, cid in [
            ({'result': {'tasks': [{'key': 'a', 'label': 'first', 'endpoints': [
                {'protocol': 'tcp', 'port': 8000, 'address': 'fixture:8000'},
                {'protocol': 'http', 'port': 8080, 'address': 'fixture:8080'}]}]}},
             'result.tasks', {'id': 'key', 'title': 'label', 'endpoints': 'endpoints'}, 'a'),
            ([{'identity': {'uuid': 'b'}, 'text': {'name': 'second', 'body': '完整题面'}}], '',
             {'id': 'identity.uuid', 'title': 'text.name', 'description': 'text.body'}, 'b'),
            ({'challengeId': 123, 'name': 'third', 'attackSolved': True}, '',
             {'id': 'challengeId', 'title': 'name', 'is_completed': 'attackSolved'}, '123'),
        ]:
            result = self.ingest(payload, items_path=items_path, fields=fields)
            self.assertTrue(result['ok'], result)
            item = catalog.execute(self.bb, {'action': 'read', 'ids': [cid]}, actor='reader')['items'][0]
            self.assertEqual(item['id'], cid)
        rows = catalog.load(self.bb)
        self.assertEqual(len(rows[0]['endpoints']), 2)
        self.assertEqual(rows[1]['description'], '完整题面')
        self.assertIs(rows[2]['is_completed'], True)

    def test_2670_paginated_items_survive_reopen_and_keep_planning_input_small(self):
        from spiritscout.blackboard import Blackboard
        from spiritscout.competition import catalog
        from spiritscout.gateway.context import estimate_input_tokens

        for page in range(27):
            rows = [{'key': str(i), 'label': f'challenge {i}', 'body': 'original evidence ' * 100}
                    for i in range(page * 100, min((page + 1) * 100, 2670))]
            result = self.ingest({'pages': rows}, items_path='pages',
                fields={'id': 'key', 'title': 'label', 'description': 'body'},
                expected_total=2670, complete=page == 26)
            self.assertTrue(result['ok'], result)
        bb = Blackboard(self.root / 'bb.db')
        self.addCleanup(bb.close)
        master = object.__new__(MasterAgent)
        master.ctx = SimpleNamespace(blackboard=bb, extra={'competition_context': {'challenges': []}})
        projected = master._competition_context()
        self.assertEqual(projected['catalog']['total'], 2670)
        self.assertTrue(projected['catalog']['complete'])
        self.assertEqual(len(projected['challenges']), 24)
        resolved = master._resolve_plan_challenges([{'tactic': 'CTF-WEB', 'challenge_id': '2669'}])
        self.assertEqual(resolved[0]['meta']['challenge']['description'], 'original evidence ' * 100)
        self.assertLess(estimate_input_tokens([{'role': 'user', 'content': str(projected)}]), 5000)
        self.assertEqual(len(catalog.load(bb)), 2670)

    def test_rejected_page_and_missing_evidence_never_overwrite_catalog(self):
        from spiritscout.competition import catalog

        self.assertTrue(self.ingest([{'key': 'a', 'label': 'original'}])['ok'])
        initial = catalog.header(self.bb)
        for rows, options in [
            ([{'key': 'b'}, {'label': 'missing id'}], {}),
            ([{'key': 'b'}, {'key': 'b'}], {}),
            ([{'key': 'b'}], {'expected_total': 100, 'complete': True}),
            ([{'key': 'b'}], {'evidence_refs': ['invented']}),
            ([{'key': 'b'}], {'base_version': 0}),
            ([{'key': 'b', 'done': 'false'}], {'fields': {'id': 'key', 'is_completed': 'done'}}),
        ]:
            result = self.ingest(rows, **options)
            self.assertFalse(result['ok'], result)
            self.assertEqual(catalog.header(self.bb), initial)
        self.assertEqual(catalog.load(self.bb)[0]['title'], 'original')

    def test_repeated_material_is_idempotent_and_cannot_read_outside_session(self):
        from spiritscout.competition import catalog

        self.assertTrue(self.ingest([{'key': 'a', 'label': 'original'}], complete=True)['ok'])
        before = catalog.header(self.bb)
        result = self.ingest([{'key': 'a', 'label': 'original'}])
        self.assertTrue(result['already_present'])
        self.assertEqual(catalog.header(self.bb), before)
        with self.assertRaisesRegex(ValueError, '当前会话'):
            catalog._file(self.bb, '../outside.json')

    def test_json_decision_import_updates_ui_and_keeps_append_only_request_prefix(self):
        import asyncio
        import copy
        import json

        from spiritscout.core.audit import NullAuditLogger
        from spiritscout.gateway.context import DecisionMemory
        from spiritscout.gateway.gateway import ChatResponse, chat_decision
        from spiritscout.web.session_state import _read_state
        from spiritscout.web.sessions import Session

        (self.root / 'listed.json').write_text(json.dumps([{'key': 'a', 'label': 'actual task'}]))
        requests = []
        async def respond(messages, **kwargs):
            requests.append(copy.deepcopy(messages))
            if len(requests) == 1:
                content = json.dumps({'skill_requests': [{'name': 'competition_catalog', 'arguments': {
                    'action': 'import', 'source_file': 'listed.json', 'base_version': 0,
                    'fields': {'id': 'key', 'title': 'label'}, 'evidence_refs': ['list-evidence'],
                    'complete': True, 'expected_total': 1}}]})
            elif len(requests) == 2:
                content = '{"skill_requests":[{"name":"competition_catalog","arguments":{"action":"read","ids":["a"]}}]}'
            else:
                content = '{"action":"wait","reason":"already read"}'
            return ChatResponse(content=content, model='fixture', prompt_tokens=10, completion_tokens=1,
                                cost_usd=0, latency_ms=0)
        memory = DecisionMemory()
        memory.blackboard, memory.agent_type = self.bb, AgentType.MASTER
        audit = NullAuditLogger()
        asyncio.run(chat_decision(SimpleNamespace(chat=AsyncMock(side_effect=respond)), [
            {'role': 'system', 'content': 'read the task'}, {'role': 'user', 'content': '{}'}],
            audit=audit, actor='master', memory=memory, response_format='json'))
        self.assertEqual(len(requests), 3)
        self.assertEqual(requests[0], requests[1][:len(requests[0])])
        self.assertEqual(requests[1], requests[2][:len(requests[1])])
        self.assertNotIn('actual task', str(requests[1]))  # 导入回执不回灌全量题面。
        self.assertIn('actual task', str(requests[2]))
        self.assertTrue(any(row['type'] == 'agent.tool_result' and row['detail'].get('name') == 'competition_catalog'
                            and row['detail']['ok'] for row in audit.records))
        progress = _read_state(Session('import-fixture', 'competition', 'fixture', self.root))['challenge_progress']
        self.assertEqual(progress['unsolved_ids'], ['a'])
        self.assertTrue(progress['catalog_complete'])

    def test_unregistered_catalog_is_visible_only_to_competition_models(self):
        from spiritscout.core.models import BlackboardLayer
        from spiritscout.gateway.world_state import snapshot

        self.assertEqual(snapshot(blackboard=self.bb)['competition_catalog']['version'], 0)
        self.bb.write(BlackboardLayer.TOPOLOGY, 'competition-session', {'mode': 'ctf'}, updated_by='fixture')
        self.assertNotIn('competition_catalog', snapshot(blackboard=self.bb))

    def test_imported_ids_are_not_hidden_by_older_platform_progress(self):
        import json

        from spiritscout.web.session_state import _read_state
        from spiritscout.web.sessions import Session

        self.assertTrue(self.ingest([{'key': 'a'}, {'key': 'b'}], complete=True)['ok'])
        session = Session('progress-fixture', 'competition', 'fixture', self.root)
        for prior in ({'solved_ids': [], 'unsolved_ids': []},
                      {'solved_ids': ['a'], 'unsolved_ids': ['a', 'legacy']}):
            with self.subTest(prior=prior):
                (self.root / 'competition_progress.json').write_text(json.dumps(prior))
                progress = _read_state(session)['challenge_progress']
                expected_solved = prior['solved_ids']
                self.assertEqual(progress['solved_ids'], expected_solved)
                expected_pending = ['b', 'legacy'] if expected_solved else ['a', 'b']
                self.assertEqual(progress['unsolved_ids'], expected_pending)
                self.assertEqual(progress['total_challenges'], len(expected_solved) + len(expected_pending))
                self.assertTrue(progress['catalog_complete'])

    def test_ui_reads_same_runtime_catalog_without_platform_adapter(self):
        from spiritscout.web.session_state import _read_state
        from spiritscout.web.sessions import Session

        self.assertTrue(self.ingest([{'key': 'a', 'label': 'first', 'done': True}, {'key': 'b', 'done': False}],
            fields={'id': 'key', 'title': 'label', 'is_completed': 'done'}, complete=True)['ok'])
        state = _read_state(Session('catalog-fixture', 'competition', 'fixture', self.root))
        progress = state['challenge_progress']
        self.assertEqual(progress['total_challenges'], 2)
        self.assertEqual(progress['solved_ids'], ['a'])
        self.assertEqual(progress['unsolved_ids'], ['b'])
        self.assertTrue(progress['catalog_complete'])


class PlatformAccessSelectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_official_cli_access_skips_http_endpoint_discovery(self):
        from spiritscout.config.settings import SystemConfig
        from spiritscout.web.session_execution import SessionExecution

        runner = object.__new__(SessionExecution)
        runner.mode = RunMode.COMPETITION
        runner.plan = SimpleNamespace(platform_profile=None, mission='使用官方工具通过 stdin 登录后分页列题',
                                      target='https://fixture.invalid', authorization=SimpleNamespace(scope=SimpleNamespace(allowed_domains=[])))
        runner.cfg = SystemConfig()
        runner.cfg.gateway.automatic_platform_extraction = True
        runner.no_llm, runner.models, runner.continuation_handled = False, [object()], False
        runner.session = SimpleNamespace(launch_request={})
        runner.manager = SimpleNamespace(_set_phase=Mock(), _persist=Mock())
        runner.audit = NullAuditLogger()
        async def extract(*args, access_plan, **kwargs):
            access_plan['method'] = 'cli'
            return None
        with patch('spiritscout.web.session_execution._llm_extract_platform', side_effect=extract), \
             patch('spiritscout.web.session_execution._llm_discover_platform', new=AsyncMock()) as discover:
            await runner._discover_platform()
        discover.assert_not_awaited()
        self.assertIsNone(runner.plan.platform_profile, 'CLI不需要虚构HTTP档案才能开工')
