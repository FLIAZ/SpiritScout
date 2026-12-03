"""普通 CTF 保持路线连续性，人工提交回执不诱发重复探测。"""
from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from spiritscout.agents.master.agent import MasterAgent
from spiritscout.agents.master.dag import TaskDAG
from spiritscout.agents.ring import RingLedger
from spiritscout.config.settings import SystemConfig
from spiritscout.core.audit import NullAuditLogger
from spiritscout.core.models import AgentType, RunMode, Task, TaskStatus
from spiritscout.ctf.agents import CTFBaseAgent
from spiritscout.ctf.flags import FlagManager, SubmitResult
from spiritscout.runtime import run_ctf_engagement
from spiritscout.tools.sandbox import sandbox_available


class CTFAutonomyTests(unittest.IsolatedAsyncioTestCase):
    def test_role_display_workflow_is_not_injected_as_model_instructions(self) -> None:
        from dataclasses import replace

        from spiritscout.agents.profiles import PROFILES, agent_prompt_parts

        for profile in PROFILES:
            with self.subTest(role=profile.key):
                display = replace(profile, workflow=('DISPLAY_STEP_FIRST', 'DISPLAY_STEP_SECOND'))
                with patch('spiritscout.agents.profiles.get_profile', return_value=display):
                    common, role = agent_prompt_parts(profile.key)
                self.assertIn(profile.duty, role)
                for step in display.workflow:
                    self.assertNotIn(step, common + role)
                self.assertEqual(display.public_view()['workflow'], list(display.workflow))

    async def test_default_routes_have_no_synthetic_angle_and_keep_progress(self) -> None:
        agent = object.__new__(CTFBaseAgent)
        agent.agent_type = AgentType.CTF_WEB
        agent.direction = 'web'
        agent.max_routes = 2
        agent.flag_manager = None
        agent.ctx = SimpleNamespace(mode=RunMode.CTF, knowledge=None, journal=None,
                                    blackboard=SimpleNamespace(read=Mock(return_value=None)))
        agent._world_snapshot = Mock(return_value={})
        agent._shared_conclusions = Mock(return_value=['已确认文件读取入口'])
        agent._shared_notes = Mock(return_value=['已排除目录遍历假设'])
        agent._shared_site = Mock(return_value={'http://fixture.test/read': '基线响应已保存'})
        agent._peer_flags = Mock(return_value=[])
        agent._solver_system_prompt = Mock(return_value='stable-system-prefix')
        agent._llm_propose_angles = AsyncMock(return_value=[])
        goal = '复用现有证据，继续验证读取限制'
        for followup in (False, True):
            for max_routes in (None, 1, 2):
                with self.subTest(followup=followup, max_routes=max_routes):
                    task = Task(task_id='route-task', task_type='ctf_solve', target='http://fixture.test',
                                agent_type=AgentType.CTF_WEB, max_routes=max_routes,
                                payload={'challenge': {'id': 'c1', 'description': '附件题面'},
                                         'node_title': goal, 'mission': goal, 'followup_goal': followup})
                    plans = await agent.plan_routes(task)
                    self.assertEqual(len(plans), 2 if max_routes == 2 else 1)
                    for plan in agent.route_templates(task) + plans:
                        self.assertEqual(plan.strategy, '')
                        self.assertEqual(plan.steps, [{'action': 'investigate'}])
                        state = {'seed': []}
                        agent._seed_messages(task, SimpleNamespace(route_id='r', name=plan.name), plan, state)
                        self.assertEqual(state['messages'][0]['content'], 'stable-system-prefix')
                        body = state['messages'][1]['content']
                        self.assertNotIn('## 本路线调查角度', body)
                        for fact in ('附件题面', goal, '已确认文件读取入口', '已排除目录遍历假设',
                                     'http://fixture.test/read', '基线响应已保存'):
                            self.assertIn(fact, body)
        self.assertEqual(agent._llm_propose_angles.await_count, 2)

    async def test_explicit_parallel_angles_are_preserved(self) -> None:
        agent = object.__new__(CTFBaseAgent)
        agent.max_routes = 2
        agent.ctx = SimpleNamespace(knowledge=None)
        angles = [{'name': 'read', 'angle': '复核已有文件读取证据'},
                  {'name': 'decode', 'angle': '独立分析附件编码'}]
        agent._llm_propose_angles = AsyncMock(return_value=angles)
        task = Task(task_id='parallel-task', task_type='ctf_solve', target='fixture',
                    agent_type=AgentType.CTF_WEB, max_routes=2)
        plans = await agent.plan_routes(task)
        self.assertEqual([(plan.name, plan.strategy) for plan in plans],
                         [(angle['name'], angle['angle']) for angle in angles])
        agent._llm_propose_angles.assert_awaited_once_with(task, 2)

    async def test_report_is_delivered_without_waiting_for_experience_model(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / 'report.md'
            report.write_text('完整解题报告和来源证据', encoding='utf-8')
            cfg = SystemConfig()
            infra = SimpleNamespace(cfg=cfg, workspace=root, experience=object(), bus=None,
                                    audit=NullAuditLogger(), close=AsyncMock())
            assembly = SimpleNamespace(single_executor=False, notes=[])
            assembler = SimpleNamespace(assemble=Mock(return_value=assembly))
            pending = asyncio.get_running_loop().create_future()

            async def old_blocking_distill(*args, **kwargs):
                await pending

            with patch('spiritscout.runtime._build_infra', AsyncMock(return_value=infra)), \
                    patch('spiritscout.runtime._make_assembler', return_value=assembler), \
                    patch('spiritscout.runtime._run_master', AsyncMock(return_value={
                        'rounds_executed': 1})), \
                    patch('spiritscout.runtime._render_writeup', AsyncMock(return_value=report)), \
                    patch('spiritscout.runtime._schedule_background_distill',
                          return_value=pending) as schedule, \
                    patch('spiritscout.runtime._distill_best_effort', old_blocking_distill), \
                    patch('spiritscout.runtime._foreground_started'), \
                    patch('spiritscout.runtime._foreground_finished'):
                result = await asyncio.wait_for(run_ctf_engagement(
                    cfg=cfg, models=[], authorization=SimpleNamespace(mode=RunMode.CTF),
                    # 多题报告在此验证；单题后台报告由 test_standalone_answers 覆盖。
                    challenges=[{'id': 'c1'}, {'id': 'c2'}], report_path=report), timeout=0.5)
                schedule.assert_called_once()
                self.assertFalse(pending.done())
                self.assertEqual(result.run_summary['experience_distill']['status'], 'queued')
                self.assertEqual(Path(result.report_path).read_text(encoding='utf-8'),
                                 '完整解题报告和来源证据')
                infra.close.assert_awaited_once()
            pending.cancel()

    async def test_dispatch_preserves_ctf_route_and_explicit_user_instruction(self) -> None:
        for mode, expected in ((RunMode.CTF, 1), (RunMode.SRC, 1),
                               (RunMode.COMPETITION, 1)):
            with self.subTest(mode=mode):
                master = object.__new__(MasterAgent)
                master.agent_id = 'master-test'
                ring = RingLedger()
                ring.steer('ctf_web', '用户补充的新证据', task_id='t1')
                observations = []

                async def solve(task: Task) -> None:
                    for _ in range(4):
                        observations.append(ring.steering_for('ctf_web', task_id='t1')['hint'])
                        await asyncio.sleep(0)
                    task.status = TaskStatus.DONE

                master.ctx = SimpleNamespace(
                    pause_gate=None, enable_llm_planning=True, ring=ring,
                    agents={AgentType.CTF_WEB: SimpleNamespace(run=solve)},
                    audit=NullAuditLogger(), extra={'run_mode': mode.value}, blackboard=None)
                master._assign_dispatch_plan = AsyncMock()
                master._steering_watch = AsyncMock()
                master._platform_release = AsyncMock()
                master._write_dag_snapshot = Mock()
                dag = TaskDAG()
                node = dag.add_node('CTF-WEB', '连续自主探索')
                task = Task(task_id='t1', task_type='ctf_solve', target='local',
                            agent_type=AgentType.CTF_WEB)
                result = await master._dispatch({
                    'dag': dag.to_dict(), 'round_no': 0, 'tasks_dispatched': [
                        {'node_id': node.node_id, 'task': task.model_dump(mode='json')}]})
                self.assertEqual(master._steering_watch.await_count, expected)
                self.assertEqual(observations, ['用户补充的新证据'] * 4)
                self.assertEqual(TaskDAG.from_dict(result['dag']).get(node.node_id).status,
                                 TaskStatus.DONE)

    async def test_completed_answer_reclaims_waiting_peer_and_preserves_followup_goal(self):
        master = object.__new__(MasterAgent)
        master.agent_id = 'master-completion'
        finished = set()
        peer_started = asyncio.Event()
        winner_done = asyncio.Event()
        peer_cancelled = asyncio.Event()
        async def solve(task):
            if task.task_id == 'winner':
                await peer_started.wait()
                finished.add('c1')
                winner_done.set()
                task.status = TaskStatus.DONE
            elif task.payload.get('followup_goal'):
                await winner_done.wait()
                await asyncio.sleep(0)
                task.status = TaskStatus.DONE
            else:
                peer_started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    peer_cancelled.set()
        master.ctx = SimpleNamespace(pause_gate=None, enable_llm_planning=False, ring=None,
            agents={AgentType.CTF_WEB: SimpleNamespace(run=solve)}, audit=NullAuditLogger(),
            extra={'run_mode': 'ctf', 'flag_manager': SimpleNamespace(local_only=True,
                                                                    completed_ids=lambda: finished)}, blackboard=None)
        master._platform_release = AsyncMock()
        master._write_dag_snapshot = Mock()
        dag = TaskDAG()
        specs = []
        for tid in ('winner', 'peer', 'followup'):
            node = dag.add_node('CTF-WEB', tid)
            dag.mark(node.node_id, TaskStatus.DISPATCHED)
            task = Task(task_id=tid, task_type='ctf_solve', target='local', agent_type=AgentType.CTF_WEB,
                        payload={'challenge': {'id': 'c1'}, 'followup_goal': tid == 'followup'})
            specs.append({'node_id': node.node_id, 'task': task.model_dump(mode='json')})
        result = await asyncio.wait_for(master._dispatch({'target': 'local', 'dag': dag.to_dict(),
            'round_no': 0, 'tasks_dispatched': specs}), 2)
        statuses = {node.title: node.status for node in TaskDAG.from_dict(result['dag']).all_nodes()}
        self.assertEqual(statuses, {'winner': TaskStatus.DONE, 'peer': TaskStatus.CANCELLED,
                                    'followup': TaskStatus.DONE})
        self.assertTrue(peer_cancelled.is_set())

    async def test_ready_dependency_starts_before_unrelated_branch_finishes(self):
        master = object.__new__(MasterAgent)
        master.agent_id = 'master-dependency'
        child_started = asyncio.Event()
        async def solve(task):
            if task.task_id == 'slow':
                await child_started.wait()
            elif task.task_id == 'child':
                child_started.set()
            task.status = TaskStatus.DONE
        master.ctx = SimpleNamespace(pause_gate=None, enable_llm_planning=False, ring=None,
            agents={AgentType.CTF_WEB: SimpleNamespace(run=solve)}, audit=NullAuditLogger(),
            extra={'run_mode': 'ctf'}, blackboard=None)
        master._platform_release = AsyncMock()
        master._write_dag_snapshot = Mock()
        dag = TaskDAG()
        specs = []
        for tid in ('source', 'slow'):
            node = dag.add_node('CTF-WEB', tid)
            dag.mark(node.node_id, TaskStatus.DISPATCHED)
            task = Task(task_id=tid, task_type='ctf_solve', target='local', agent_type=AgentType.CTF_WEB)
            specs.append({'node_id': node.node_id, 'task': task.model_dump(mode='json')})
        child = dag.add_node('CTF-WEB', 'child', depends_on=[specs[0]['node_id']])
        async def dispatch(state, *, live_dag, **kwargs):
            self.assertEqual([node.node_id for node in live_dag.ready_nodes()], [child.node_id])
            live_dag.mark(child.node_id, TaskStatus.DISPATCHED)
            task = Task(task_id='child', task_type='ctf_solve', target='local', agent_type=AgentType.CTF_WEB)
            return {'tasks_dispatched': [{'node_id': child.node_id, 'task': task.model_dump(mode='json')}]}
        master._meta_plan = dispatch
        result = await asyncio.wait_for(master._dispatch({'target': 'local', 'dag': dag.to_dict(),
            'round_no': 0, 'tasks_dispatched': specs}), 2)
        self.assertTrue(child_started.is_set())
        self.assertTrue(all(node.status == TaskStatus.DONE for node in TaskDAG.from_dict(result['dag']).all_nodes()))
        self.assertEqual(len(result['tasks_dispatched']), 1)

    @staticmethod
    def _solver(submit_fn=None) -> tuple:
        agent = object.__new__(CTFBaseAgent)
        agent.agent_id = 'ctf-web-test'
        agent.agent_type = AgentType.CTF_WEB
        agent.ctx = SimpleNamespace(audit=NullAuditLogger(), mode=RunMode.CTF)
        agent.flag_manager = FlagManager(submit_fn=submit_fn)
        agent._record_flag = Mock()
        task = Task(task_id='t1', task_type='ctf_solve', target='local',
                    agent_type=AgentType.CTF_WEB, payload={'challenge': {'id': 'c1'}})
        return agent, task, SimpleNamespace(name='solve')

    async def test_manual_receipt_keeps_model_judgment_and_reports_no_submission(self) -> None:
        agent, task, route = self._solver()
        for _ in range(2):
            out = await agent._tool_submit_flag(task, route, {}, {
                'flag': 'SYC{fixture}', 'note': '已有完整来源与独立复现证据'})
            self.assertFalse(out.stop)
            self.assertIn('未配置提交接口', out.text)
            self.assertIn('人工提交', out.text)
            self.assertIn('无需重复', out.text)
            self.assertNotIn('已登记并提交', out.text)
        self.assertEqual(agent.flag_manager.stats()['accepted'], 0)
        self.assertEqual(agent.flag_manager.stats()['submitted'], 0)

    async def test_configured_but_unresolved_endpoint_is_not_manual_success(self) -> None:
        async def unresolved(value: str, challenge: str) -> SubmitResult:
            return SubmitResult(None, '仍在判定')

        agent, task, route = self._solver(unresolved)
        agent.flag_manager.max_attempts = 1
        out = await agent._tool_submit_flag(task, route, {}, {'flag': 'SYC{fixture}'})
        self.assertFalse(out.stop)
        self.assertIn('未获平台判定', out.text)
        self.assertNotIn('人工提交', out.text)


class ContinuousInvestigationTests(unittest.IsolatedAsyncioTestCase):
    async def test_automatic_research_updates_reach_teacher_under_pressure_and_preserve_request_prefix(self):
        import copy
        import json

        from spiritscout.gateway.gateway import ChatResponse

        requests = []
        async def chat(request, **kwargs):
            requests.append(copy.deepcopy(request))
            return ChatResponse(content='{"action":"wait","reason":"由学生继续验证"}', model='fixture',
                                prompt_tokens=100, completion_tokens=10, cost_usd=0, latency_ms=0)
        self.master.ctx.gateway = SimpleNamespace(chat=AsyncMock(side_effect=chat))
        self.master._world_state = lambda: {'authorization': '保留授权原话' * 6000}
        state = {'target': 'fixture', 'dag': TaskDAG().to_dict()}
        progress = {'tasks': [{'task_id': 'student'}], 'completed_tasks': []}
        ring = self.master.ctx.ring
        first = {'turn': 1, 'text': '真实回连已命中，不能再依据无公网出口发提示。'}
        ring.record_research_update('student', 'r', first)
        instruction = ring.steer('ctf_web', '旧指导', task_id='student')
        correction = '纠正旧前提：' + '已核对现场条件。' * 150 + '尾部的原始执行引用仍须可见。'
        ring.steering_feedback('ctf_web', task_id='student', route_id='r', instruction_id=instruction,
                               status='accepted', detail=correction)
        progress['tasks'][0]['steering'] = ring.steerings_for('ctf_web', task_id='student')
        await self.master._llm_investigation(state, progress, ['assistance_needed'], [])
        initial = json.loads(next(m['content'] for m in requests[0] if m['role'] == 'user'))['snapshot']
        updates = initial['research_updates']
        self.assertNotIn('format', updates, '默认模式保留原请求，候选优化须经对照再启用')
        entries = ([row for routes in updates['tasks'].values() for records in routes.values() for row in records.values()]
                   if updates.get('format') == 'research_by_route_v1' else list(updates.values()))
        self.assertIn(first['text'], [row['text'] for row in entries])
        self.assertEqual(initial['instruction_feedback'][instruction]['feedback']['student|r']['detail'], correction)
        self.assertNotIn(correction, str(initial['progress']), '纠正正文只发送一份')
        ring.record_research_update('student', 'r', {'turn': 2, 'text': '新的对照仍待验证。'})
        await self.master._llm_investigation(state, progress, ['assistance_needed'], [])
        self.assertEqual(requests[1][:len(requests[0])], requests[0], '新进展只追加，保留已发送的缓存前缀')
        patch = json.loads(requests[1][-1]['content'])['patch']
        self.assertTrue(any(row['path'].startswith('/research_updates/') for row in patch))
        self.assertEqual(len(requests), 2, '自动同步本身没有额外模型请求')

    async def test_investigation_preserves_active_dependencies_and_reads_archived_plan_without_an_extra_call(self):
        import json

        from spiritscout.blackboard.exchange import execute
        from spiritscout.gateway.gateway import ChatResponse

        self.master.ctx.extra['execution_style'] = 'continuous'
        dag = TaskDAG()
        original = dag.add_node('CTF-WEB@original', '早期成立的能力', meta={'challenge': {'id': 'c1'}})
        dag.mark(original.node_id, TaskStatus.DONE)
        for index in range(20):
            old = dag.add_node(f'CTF-WEB@{index}', f'历史阶段 {index}', meta={'challenge': {'id': 'c1'}})
            dag.mark(old.node_id, TaskStatus.DONE)
        active = dag.add_node('CTF-REVERSE', '使用已有能力验证新未知', depends_on=[original.node_id],
                              meta={'challenge': {'id': 'c1'}})
        self.master._write_dag_snapshot(dag)
        self.master.ctx.gateway.chat = AsyncMock(return_value=ChatResponse(
            content='{"action":"wait","reason":"继续当前研究"}', model='fixture',
            prompt_tokens=100, completion_tokens=10, cost_usd=0, latency_ms=0))
        await self.master._llm_investigation({'target': 'fixture', 'dag': dag.to_dict()},
                                           {'tasks': [], 'completed_tasks': []}, ['start'], [])
        messages = self.master.ctx.gateway.chat.call_args.args[0]
        snapshot = json.loads(next(row['content'] for row in messages if row['role'] == 'user'))['snapshot']
        self.assertEqual({row['node_id'] for row in snapshot['existing_nodes']},
                         {original.node_id, old.node_id, active.node_id})
        self.assertEqual(snapshot['plan_history']['total'], 22)
        ref = snapshot['plan_history']['blackboard_ref']
        parts, offset = [], 0
        while True:
            page = execute(self.bb, 'blackboard_read', {**ref, 'offset': offset, 'limit': 12000},
                           actor='master', agent_type=AgentType.MASTER)
            self.assertTrue(page['ok'], page)
            parts.append(page['content'])
            if not page['has_more']:
                break
            self.assertGreater(page['next_offset'], offset)
            offset = page['next_offset']
        self.assertEqual(len(json.loads(''.join(parts))['dag_snapshot']), 22)
        self.assertEqual(self.master.ctx.gateway.chat.await_count, 1, '有完整内联依据时不为计划视图额外调用模型')

    async def test_help_question_is_preserved_once_and_missing_answer_is_explicit_failure(self):
        import json

        from spiritscout.core.exceptions import SpiritScoutError
        from spiritscout.gateway.gateway import ChatResponse

        replies = ['{"action":"wait","reason":"提供提示后由学生验证","guidance_answers":'
                   '[{"request_id":"help-one","hint":"先核对响应来源。"}]}',
                   '{"action":"wait","reason":"继续等待"}']
        messages = []
        async def chat(request, **kwargs):
            messages.append(request)
            return ChatResponse(content=replies[len(messages)-1], model='fixture', prompt_tokens=100,
                                completion_tokens=10, cost_usd=0, latency_ms=0)
        self.master.ctx.gateway = SimpleNamespace(chat=AsyncMock(side_effect=chat))
        self.master.ctx.extra['execution_style'] = 'continuous'
        self.master._world_state = lambda: {'authorization': '保留原始约束' * 6000}
        question = {'id': 'help-one', 'task_id': 'student', 'question': '究竟哪个前提尚未验证？',
                    'tried': '已比较两个响应，无法区分', 'status': 'pending', 'evidence_refs': ['original-execution']}
        progress = {'tasks': [{'task_id': 'student', 'assistance_requests': [question]}], 'completed_tasks': []}
        state = {'target': 'fixture', 'dag': TaskDAG().to_dict()}
        self.assertEqual((await self.master._llm_investigation(state, progress, ['guidance_requested'], []))['action'], 'wait')
        snapshot = json.loads(next(m['content'] for m in messages[0] if m['role'] == 'user'))['snapshot']
        self.assertEqual(snapshot['guidance_requests'], [question], '投影不能丢掉必须答复的求助')
        self.assertNotIn('assistance_requests', str(snapshot['progress']), '求助只传一次，避免上下文重复')
        with self.assertRaisesRegex(SpiritScoutError, '未答复'):
            await self.master._llm_investigation(state, progress, ['guidance_requested'], [])
        self.assertEqual(len(messages), 2, '无效答复不触发后台无限重试')

    async def test_finished_recipient_hint_cannot_fail_valid_coordination(self):
        answers, hints = self.master._mentor_outputs({'hints': [{'task_id': 'already-finished', 'hint': '迟到提示'}]}, [], [])
        self.assertEqual((answers, hints), ([], []))

    async def test_productive_exploration_does_not_call_teacher_per_result_or_elapsed_interval(self):
        from spiritscout.ctf.light_exploration import record_progress
        from spiritscout.tools.invocation import ExecutionScope
        from spiritscout.tools.journal import ExecutionJournal
        from spiritscout.tools.spec import ToolResult

        journal = ExecutionJournal(self.bb, self.root, 'independent-work')
        self.master.ctx.journal = journal
        self.master._EXECUTION_FEEDBACK_INTERVAL = .001
        async def solve(task):
            self.save_task(task, TaskStatus.RUNNING)
            model_state = {}
            for index in range(20):
                identifier = f'fresh-{index}'
                journal.begin(identifier, 'fixture', identifier, 'safe', scope=ExecutionScope(task_id=task.task_id))
                journal.transition(identifier, 'succeeded', result=ToolResult(tool='fixture', ok=True, stdout=f'新结果 {index}'))
                if index % 5 == 0:
                    result = record_progress(self.bb, model_state, {'text': '按新观察补齐机制', 'exploration': {
                        'intent': '还原归档流程', 'attempt': f'中性样本{index}', 'mechanism': {
                            'objective': '还原归档流程', 'remaining_unknowns': [f'待确认-{20-index}']}}},
                        actor='fixture', agent_type=AgentType.CTF_WEB,
                        source={'task_id': task.task_id, 'route_id': 'neutral'})
                    self.assertTrue(result['ok'], result)
                await asyncio.sleep(.002)
            self.save_task(task, TaskStatus.DONE)
        self.master.ctx.agents = {AgentType.CTF_WEB: SimpleNamespace(run=solve)}
        async def decide(state, progress, events, feed):
            if not state['tasks_dispatched']:
                return {'action': 'continue', 'reason': '委托学生独立研究', 'dag_nodes': [
                    {'tactic': 'CTF-WEB', 'title': '自主探索当前问题', 'challenge_id': 'c1'}]}
            self.assertFalse(progress['tasks'], '持续取得不同结果时不需要老师安排下一步')
            return {'action': 'finish', 'reason': '夹具任务已交付'}
        self.master._llm_investigation = AsyncMock(side_effect=decide)
        await asyncio.wait_for(self.run_master(), 2)
        self.assertEqual(self.master._llm_investigation.await_count, 2, '仅初始委托与最终交接')

    async def test_correction_arriving_during_teaching_discards_stale_hint_and_replans_once(self):
        started, corrected = asyncio.Event(), asyncio.Event()
        reviews = 0
        ring = self.master.ctx.ring
        correction = '已收到真实回连，旧的“没有出口”前提不成立。'
        async def solve(task):
            self.save_task(task, TaskStatus.RUNNING)
            instruction = ring.steer('ctf_web', '核对通道', task_id=task.task_id)
            ring.steering_feedback('ctf_web', task_id=task.task_id, route_id='route',
                                   instruction_id=instruction, status='accepted', detail='需要核对观测条件')
            await started.wait()
            ring.steering_feedback('ctf_web', task_id=task.task_id, route_id='route',
                                   instruction_id=instruction, status='accepted', detail=correction)
            corrected.set()
            while not ring.hints_for(task.task_id):
                await asyncio.sleep(.001)
            self.assertEqual([row['hint'] for row in ring.hints_for(task.task_id)], ['依据新回连验证剩余条件'])
            self.save_task(task, TaskStatus.DONE)
        self.master.ctx.agents = {AgentType.CTF_WEB: SimpleNamespace(run=solve)}
        async def decide(state, progress, events, feed):
            nonlocal reviews
            if not state['tasks_dispatched']:
                return {'action': 'continue', 'reason': '自主探索', 'dag_nodes': [
                    {'tactic': 'CTF-WEB', 'title': '验证通道', 'challenge_id': 'c1'}]}
            if not progress['tasks']:
                return {'action': 'finish', 'reason': '夹具已交付'}
            reviews += 1
            tid = progress['tasks'][0]['task_id']
            if reviews == 1:
                started.set()
                await corrected.wait()
                return {'action': 'wait', 'reason': '迟到的旧判断',
                        'hints': [{'task_id': tid, 'hint': '继续按没有出口处理'}]}
            self.assertIn('feedback_changed', events)
            self.assertIn(correction, str(progress['tasks'][0]['steering']))
            return {'action': 'wait', 'reason': '已按纠正后的依据提供参考',
                    'hints': [{'task_id': tid, 'hint': '依据新回连验证剩余条件'}]}
        self.master._llm_investigation = AsyncMock(side_effect=decide)
        await asyncio.wait_for(self.run_master(), 2)
        self.assertEqual(reviews, 2, '一次事实纠正仅补一次决策，不形成定时复盘')

    async def test_plan_evidence_revision_wakes_teacher_discards_stale_decision_and_updates_running_student(self):
        from spiritscout.core.models import BlackboardLayer

        self.bb.write(BlackboardLayer.ASSET, 'sample', {'value': 'sample-v1'})
        started, revised = asyncio.Event(), asyncio.Event()
        reviews = 0
        async def solve(task):
            self.save_task(task, TaskStatus.RUNNING)
            self.bb.write(BlackboardLayer.ASSET, 'sample', {'value': 'sample-v2'})
            await started.wait()
            self.bb.write(BlackboardLayer.ASSET, 'sample', {'value': 'sample-v3'})
            revised.set()
            while task.payload.get('plan_revision') != 1:
                await asyncio.sleep(.001)
            self.assertEqual(task.payload['investigation_contract']['conditions'], '样本三已复核')
            self.assertFalse(any(row['hint'] == '基于样本二的过期提示'
                                 for row in self.master.ctx.ring.hints_for(task.task_id)))
            self.save_task(task, TaskStatus.DONE)
        self.master.ctx.agents = {AgentType.CTF_WEB: SimpleNamespace(run=solve)}
        async def decide(state, progress, events, feed):
            nonlocal reviews
            if not state['tasks_dispatched']:
                return {'action': 'continue', 'reason': '自主核对来源', 'dag_nodes': [
                    {'tactic': 'CTF-WEB', 'title': '核对样本', 'challenge_id': 'c1',
                     'evidence_refs': ['asset:sample@1'], 'success_criteria': '确认实际样本来源'}]}
            if not progress['tasks']:
                return {'action': 'finish', 'reason': '本地夹具完成'}
            reviews += 1
            self.assertIn('evidence_changed', events)
            node = next(iter(state['dag'].values()))
            review = node['meta']['evidence_review']
            if reviews == 1:
                started.set()
                await revised.wait()
                return {'action': 'wait', 'reason': '生成期间依据再次变化',
                        'hints': [{'task_id': progress['tasks'][0]['task_id'], 'hint': '基于样本二的过期提示'}]}
            self.assertEqual(review['sources'][0]['current_version'], 3)
            return {'action': 'wait', 'reason': '按新依据接续当前任务', 'plan_updates': [
                {'node_id': node['node_id'], 'revision': 0, 'reason': '已核对样本三的适用条件',
                 'review_token': review['token'], 'conditions': '样本三已复核'}]}
        self.master._llm_investigation = AsyncMock(side_effect=decide)
        result = await asyncio.wait_for(self.run_master(), 3)
        self.assertEqual(reviews, 2, '每次依据变化才调整；确认后不重复唤醒')
        self.assertEqual(self.master._llm_investigation.await_count, 4, '初始委托、两次变化与最终交接')
        self.assertEqual(len(result['dag_nodes']), 1, '修订沿用原节点和执行者，不重新派发')

    async def test_mechanism_basis_wakes_teacher_without_help_request_or_dag_reference(self):
        from spiritscout.blackboard.exchange import execute
        from spiritscout.core.models import BlackboardLayer

        self.bb.write(BlackboardLayer.ASSET, 'source', {'value': 'first neutral sample'})
        started, revised = asyncio.Event(), asyncio.Event()
        reviews = 0
        async def solve(task):
            self.save_task(task, TaskStatus.RUNNING)
            result = execute(self.bb, 'exploration_write', {'node_type': 'goal', 'text': '还原归档结果',
                'state': 'running', 'mechanism': {'objective': '还原归档结果', 'capability_refs': ['asset:source@1'],
                'remaining_unknowns': ['输入版本']}}, actor='fixture', agent_type=AgentType.CTF_WEB,
                source={'task_id': task.task_id})
            self.assertTrue(result['ok'], result)
            self.bb.write(BlackboardLayer.ASSET, 'source', {'value': 'second neutral sample'})
            await started.wait()
            self.bb.write(BlackboardLayer.ASSET, 'source', {'value': 'revised neutral sample'})
            revised.set()
            while not any(row['hint'] == '按新样本复核条件' for row in self.master.ctx.ring.hints_for(task.task_id)):
                await asyncio.sleep(.001)
            self.assertFalse(any(row['hint'] == '过期的样本提示' for row in self.master.ctx.ring.hints_for(task.task_id)))
            self.save_task(task, TaskStatus.DONE)
        self.master.ctx.agents = {AgentType.CTF_WEB: SimpleNamespace(run=solve)}
        async def decide(state, progress, events, feed):
            nonlocal reviews
            if not state['tasks_dispatched']:
                return {'action': 'continue', 'reason': '自主探索', 'dag_nodes': [
                    {'tactic': 'CTF-WEB', 'title': '分析归档', 'challenge_id': 'c1'}]}
            if not progress['tasks']:
                return {'action': 'finish', 'reason': '中性样本完成'}
            reviews += 1
            if reviews == 1:
                self.assertIn('research_model_changed', events)
                started.set()
                await revised.wait()
                return {'action': 'wait', 'reason': '依据更新', 'hints': [
                    {'task_id': progress['tasks'][0]['task_id'], 'hint': '过期的样本提示'}]}
            model = self.master._world_state()['research_models']['items'][0]
            self.assertEqual(model['basis_changes'], [{'ref': 'asset:source@1', 'current_version': 3}])
            return {'action': 'wait', 'reason': '校准依据', 'hints': [
                {'task_id': progress['tasks'][0]['task_id'], 'hint': '按新样本复核条件'}]}
        self.master._llm_investigation = AsyncMock(side_effect=decide)
        await asyncio.wait_for(self.run_master(), 3)
        self.assertEqual(reviews, 2)
        self.assertEqual(self.master._llm_investigation.await_count, 4)

    async def test_invalid_plan_receipt_requests_correction_without_fixed_retry_rounds(self):
        from spiritscout.core.exceptions import SpiritScoutError

        async def solve(task):
            self.save_task(task, TaskStatus.DONE)
        self.master.ctx.agents = {AgentType.CTF_WEB: SimpleNamespace(run=solve)}
        calls = 0
        async def decide(state, progress, events, feed):
            nonlocal calls
            calls += 1
            if calls == 1:
                return {'action': 'continue', 'reason': '包含错误依赖', 'dag_nodes': [
                    {'tactic': 'CTF-WEB', 'title': '核对样本', 'depends_on': ['MISSING'], 'challenge_id': 'c1'}]}
            if calls == 2:
                self.assertIn('decision_rejected', events)
                self.assertIn('未知战术', self.master.ctx.extra['last_plan_result']['rejected'])
                return {'action': 'continue', 'reason': '根据失败回执修正依赖', 'dag_nodes': [
                    {'tactic': 'CTF-WEB', 'title': '核对样本', 'challenge_id': 'c1'}]}
            return {'action': 'finish', 'reason': '本地样本交付'}
        self.master._llm_investigation = AsyncMock(side_effect=decide)
        await asyncio.wait_for(self.run_master(), 3)
        self.assertEqual(calls, 3)
        bad = {'action': 'continue', 'reason': '同一错误', 'plan_updates': [{'node_id': [], 'revision': 0, 'reason': 'bad'}]}
        self.master._llm_investigation = AsyncMock(return_value=bad)
        with self.assertRaises(SpiritScoutError):
            await asyncio.wait_for(self.run_master(), 3)
        self.assertEqual(self.master._llm_investigation.await_count, 2, '相同现场同一错误只反馈一次，不定时空转')

    async def test_failed_prerequisite_receives_mechanical_feedback_and_resumes_same_plan(self):
        attempts = 0
        feedback_seen = False
        async def source(task):
            nonlocal attempts
            attempts += 1
            self.save_task(task, TaskStatus.FAILED if attempts == 1 else TaskStatus.DONE)
        async def follow(task):
            self.save_task(task, TaskStatus.DONE)
        self.master.ctx.agents = {AgentType.CTF_WEB: SimpleNamespace(run=source),
                                  AgentType.CTF_REVERSE: SimpleNamespace(run=follow)}
        async def decide(state, progress, events, feed):
            nonlocal feedback_seen
            nodes = list(state['dag'].values())
            if not nodes:
                return {'action': 'continue', 'reason': '先建立前置能力，再验证未知', 'dag_nodes': [
                    {'tactic': 'CTF-WEB', 'title': '准备样本', 'challenge_id': 'c1'},
                    {'tactic': 'CTF-REVERSE', 'title': '验证样本', 'depends_on': ['CTF-WEB'], 'challenge_id': 'c1'}]}
            failed = next((node for node in nodes if node['status'] == 'failed'), None)
            if failed:
                feedback_seen = True
                self.assertIn('decision_rejected', events)
                self.assertIn('没有可运行执行者', self.master.ctx.extra['last_plan_result']['rejected'])
                return {'action': 'continue', 'reason': '据实际失败回执修订前置任务', 'plan_updates': [
                    {'node_id': failed['node_id'], 'revision': 0, 'reason': '补齐样本后接续同一目标', 'retry': True}]}
            if any(node['status'] != 'done' for node in nodes):
                return {'action': 'wait', 'reason': '在途任务仍在执行'}
            return {'action': 'finish', 'reason': '本地样本已验证'}
        self.master._llm_investigation = AsyncMock(side_effect=decide)
        result = await asyncio.wait_for(self.run_master(), 3)
        self.assertTrue(feedback_seen)
        self.assertEqual(attempts, 2)
        self.assertEqual(len(result['dag_nodes']), 2)
        self.assertTrue(all(node['status'] == 'done' for node in result['dag_nodes']))

    async def test_stage_completion_requires_owned_successful_evidence(self):
        from spiritscout.core.exceptions import SpiritScoutError
        from spiritscout.tools.invocation import ExecutionScope
        from spiritscout.tools.journal import ExecutionJournal

        journal = ExecutionJournal(self.bb, self.root, 'handoff-basis')
        self.master.ctx.journal = journal
        task = Task(task_id='active', agent_type=AgentType.CTF_WEB, task_type='ctf_solve', target='local')
        self.master.ctx.agents = {AgentType.CTF_WEB: SimpleNamespace(_finish_stage_handoff=lambda: None)}
        job = asyncio.create_task(asyncio.Event().wait())
        try:
            running = {job: ({}, task)}
            for identifier, tid, status in [('owned', 'active', 'succeeded'), ('foreign', 'other', 'succeeded'),
                                             ('failed', 'active', 'failed')]:
                journal.begin(identifier, 'fixture', identifier, 'safe', scope=ExecutionScope(task_id=tid))
                journal.transition(identifier, status)
            for refs in ([], ['foreign'], ['failed'], ['missing']):
                with self.subTest(refs=refs), self.assertRaises(SpiritScoutError):
                    self.master._stage_handoffs([{'task_id': 'active', 'status': 'completed', 'reason': '交付',
                                                 'evidence_refs': refs}], running)
            accepted = self.master._stage_handoffs([{'task_id': 'active', 'status': 'completed',
                'reason': '已完成阶段验证', 'evidence_refs': ['owned']}], running)
            self.assertEqual(accepted[0][0], 'active')
            self.assertIsNone(self.master.ctx.ring.stage_handoff_for('active'), '校验不能提前执行控制')
        finally:
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)

    async def test_explicit_help_bypasses_pending_instruction_and_can_handoff_without_replaying(self):
        from spiritscout.agents.sub.cache import LocalSharedCache
        from spiritscout.core.models import BlackboardLayer, RouteState
        from spiritscout.ctf.tool_schemas import CTF_TOOL_SCHEMAS
        from spiritscout.tools.invocation import ExecutionScope
        from spiritscout.tools.journal import ExecutionJournal
        from spiritscout.tools.spec import ToolResult

        journal = ExecutionJournal(self.bb, self.root, 'feedback-chain')
        self.master.ctx.journal = journal
        self.master._EXECUTION_FEEDBACK_INTERVAL = .005
        worker = object.__new__(CTFBaseAgent)
        worker.agent_id, worker.agent_type, worker.direction = 'worker', AgentType.CTF_WEB, 'web'
        worker.cache = LocalSharedCache()
        worker.tool_schemas = [schema for schema in CTF_TOOL_SCHEMAS if schema['function']['name'] == 'ask_master']
        worker.ctx = SimpleNamespace(ring=self.master.ctx.ring, audit=self.master.ctx.audit,
            journal=journal, blackboard=self.bb, builtin_ctx={}, gateway=SimpleNamespace(_model='fixture'))
        tasks, routes, states = [], [], []
        async def solve(task):
            tasks.append(task)
            route = RouteState(route_id=f'route-{len(tasks)}', task_id=task.task_id, name='solve')
            routes.append(route)
            state = {'messages': [{'role': 'system', 'content': 'stable'}, {'role': 'user', 'content': '本次目标'}],
                     'turn': 1, 'observations': []}
            if len(tasks) > 1:
                original = journal.latest_checkpoint('ctf_conversation', f'{tasks[0].task_id}:{routes[0].route_id}')['state']['messages']
                worker._inherit_conversation(task, route, state)
                self.assertEqual(state['messages'][:len(original)], original, '接续原始对话')
                self.assertEqual(state['normal_evidence_memory'], states[0]['normal_evidence_memory'])
                self.assertEqual(state['normal_context_archives'], states[0]['normal_context_archives'])
                state['normal_evidence_memory']['items'].clear()
                self.assertTrue(states[0]['normal_evidence_memory']['items'], '新任务不能改写旧证据笔记')
                self.save_task(task, TaskStatus.DONE)
                return
            states.append(state)
            state['normal_evidence_memory'] = {'revision': 3, 'items': [{
                'id': 'cookie-rendering', 'kind': 'hypothesis', 'text': '有效凭据可能改变页面，尚未验证', 'sources': []}]}
            state['normal_context_archives'] = {'old-source': {'end': 1, 'message': {'role': 'user', 'content': '已归档定位'}}}
            self.save_task(task, TaskStatus.RUNNING)
            journal.begin('baseline-inv', 'fixture', 'baseline', 'safe', scope=ExecutionScope(task_id=task.task_id))
            journal.transition('baseline-inv', 'succeeded', result=ToolResult(tool='fixture', ok=True, stdout='表单和响应已保存'))
            self.master.ctx.ring.steer('ctf_web', '保留已有证据', task_id=task.task_id)
            reply = await worker._run_tool_call_inner(task, route, state, {'name': 'ask_master', 'arguments': {
                'question': '基线已经完成，但还不能区分浏览器执行与服务端抓取，下一步应如何验证？',
                'tried': '已保存表单和原始响应，普通请求不能区分两种解释', 'evidence_refs': ['baseline-inv']}})
            self.assertTrue(reply.ok, reply.text)
            self.assertIn('区分浏览器执行', reply.text)
            while worker._finish_stage_handoff(task, route, state) is None:
                await asyncio.sleep(.001)
            self.save_task(task, TaskStatus.DONE)
            summary = worker._summarize(task, [route])
            self.bb.write(BlackboardLayer.TASK_STATE, task.task_id,
                {'task': task.model_dump(mode='json'), 'routes': [route.model_dump(mode='json')], 'summary': summary})
        worker.run = solve
        self.master.ctx.agents = {AgentType.CTF_WEB: worker}
        async def decide(state, progress, events, feed):
            if not tasks:
                return {'action': 'continue', 'reason': '先完成阶段基线', 'dag_nodes': [
                    {'tactic': 'CTF-WEB', 'title': '交付基线', 'challenge_id': 'c1',
                     'expected_information': '表单和响应', 'unknowns_to_resolve': ['入口行为']}]}
            if progress['tasks']:
                self.assertIn('guidance_requested', events)
                signal = progress['tasks'][0]['execution_feedback']
                self.assertEqual(signal['completed_calls'], 1)
                self.assertFalse(progress['tasks'][0]['discoveries'])
                request = progress['tasks'][0]['assistance_requests'][0]
                return {'action': 'wait', 'reason': '基线足够，交接后接续验证',
                    'guidance_answers': [{'request_id': request['id'], 'hint': '先选择能区分浏览器执行与抓取的可观察信号。'}],
                    'steering': [{'agent': 'ctf_web', 'task_id': tasks[0].task_id, 'hint': '重复的长指导'}],
                    'handoff_tasks': [
                    {'task_id': tasks[0].task_id, 'status': 'completed', 'reason': '基线阶段已交付',
                     'evidence_refs': ['baseline-inv'], 'resolved_unknowns': ['入口行为'], 'remaining_unknowns': ['浏览器执行']}]}
            if len(tasks) == 1:
                delivered = progress['completed_tasks'][0]['handoff']
                self.assertEqual(delivered['stage_status'], 'completed')
                self.assertEqual(delivered['remaining_unknowns'], ['浏览器执行'])
                return {'action': 'continue', 'reason': '复用基线转入验证', 'dag_nodes': [
                    {'tactic': 'CTF-WEB@verify', 'title': '验证执行行为', 'challenge_id': 'c1',
                     'depends_on': ['CTF-WEB'], 'continue_from': {'task_id': tasks[0].task_id, 'route_id': routes[0].route_id}}]}
            return {'action': 'finish', 'reason': '夹具中的阶段协作已验证，未宣称题目已解出'}
        self.master._llm_investigation = AsyncMock(side_effect=decide)
        result = await asyncio.wait_for(self.run_master(), 2)
        self.assertEqual(len(tasks), 2)
        self.assertEqual(len(journal.list_recent()), 1, '接续对话没有重放工具')
        self.assertEqual(self.master._llm_investigation.await_count, 4)
        self.assertEqual(result['rounds_executed'], 0)
        from spiritscout.core.audit import read_record
        events = [read_record(line) for line in (self.root / 'audit.jsonl').read_text().splitlines()]
        self.assertFalse(any(row['type'] == 'master.reply_failed' for row in events))
        self.assertTrue(any(row['type'] == 'decision.change' and row['detail'].get('action') == 'guidance_deferred' for row in events))

    @unittest.skipUnless(sandbox_available(), '需要现有 Linux/bubblewrap')
    async def test_user_guidance_reaches_agent_waiting_on_real_background_process(self):
        from spiritscout.ctf.agents import _ToolOutcome
        from spiritscout.gateway.world_state import record_user_statement
        from spiritscout.tools.background import ShellJobs

        jobs = ShellJobs(str(self.root), audit=self.master.ctx.audit)
        self.addAsyncCleanup(jobs.aclose)
        started = asyncio.Event()
        worker = object.__new__(CTFBaseAgent)
        worker.agent_id, worker.agent_type = 'continuous-worker', AgentType.CTF_WEB
        worker.ctx = SimpleNamespace(ring=self.master.ctx.ring, audit=self.master.ctx.audit)
        job_id = ''
        async def wait_inner(*args):
            result = await jobs.wait(job_id, contains='NEVER', timeout=240)
            return _ToolOutcome(ok=result.ok, text=result.stdout)
        worker._run_tool_call_inner = wait_inner
        async def solve(task):
            nonlocal job_id
            self.save_task(task, TaskStatus.RUNNING)
            job_id = (await jobs.start('printf READY; sleep 20')).parsed['job_id']
            started.set()
            outcome = await worker._run_tool_call(task, SimpleNamespace(route_id='r'),
                {'instruction_state': {}}, {'id': 'wait', 'name': 'shell_wait', 'arguments': {'job_id': job_id}})
            self.assertTrue(outcome.metadata['wait_interrupted'])
            await jobs.stop(job_id)
            self.save_task(task, TaskStatus.DONE)
        worker.run = solve
        self.master.ctx.agents = {AgentType.CTF_WEB: worker}
        async def decide(state, progress, events, feed):
            if not state['tasks_dispatched']:
                return {'action': 'continue', 'reason': '读取当前结果', 'dag_nodes': [
                    {'tactic': 'CTF-WEB', 'title': '观察本地进程', 'challenge_id': 'c1'}]}
            if feed:
                return {'action': 'wait', 'reason': '等待执行者停止回执', 'reply': '停止要求已转达，等待执行者回执。',
                        'steering': [{'agent': 'ctf_web', 'task_id': progress['tasks'][0]['task_id'],
                                      'hint': '用户要求停止当前后台进程'}]}
            return {'action': 'finish', 'reason': '停止操作已完成'}
        self.master._llm_investigation = AsyncMock(side_effect=decide)
        pending = asyncio.create_task(self.run_master())
        try:
            await asyncio.wait_for(started.wait(), 1)
            message = {'kind': 'message', 'text': '停止当前后台进程', 'statement_id': 'stop-process'}
            record_user_statement(self.bb, message)
            self.master.ctx.extra['user_inbox'].append(message)
            await asyncio.wait_for(pending, 2)
            self.assertEqual(jobs.get(job_id).status, 'stopped')
            self.assertEqual(self.master._llm_investigation.await_count, 3)
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)

    async def test_decisions_reuse_request_prefix_and_do_not_send_round_control(self):
        import copy
        import json

        from spiritscout.gateway.gateway import ChatResponse

        requests = []
        async def chat(messages, **kwargs):
            requests.append(copy.deepcopy(messages))
            return ChatResponse(content='{"action":"wait","reason":"等待实际结果","reply":"已收到。"}',
                                model='fixture', prompt_tokens=100, completion_tokens=10,
                                cost_usd=0, latency_ms=0)
        self.master.ctx.gateway = SimpleNamespace(chat=AsyncMock(side_effect=chat))
        self.master.ctx.extra['execution_style'] = 'continuous'
        drain = AsyncMock()
        self.master.ctx.extra['verification_drain'] = drain
        state = {'target': 'local://fixture', 'dag': TaskDAG().to_dict(), 'round_no': 31,
                 'round_views': [{'round': 30}], 'tasks_dispatched': []}
        progress = {'tasks': [], 'completed_tasks': []}
        for event in ('start', 'user_input'):
            await self.master._llm_investigation(state, progress, [event], [])
        self.assertEqual(len(requests), 2)
        self.assertEqual(drain.await_count, 2, '没有在途执行者时，决策前交接独立复核结果')
        self.assertEqual(requests[0], requests[1][:len(requests[0])], '同一次调查追加变化，保持已发请求前缀')
        payload = json.loads(next(message['content'] for message in requests[0] if message['role'] == 'user'))['snapshot']
        for field in ('round', 'round_no', 'views', 'continue_iteration'):
            self.assertNotIn(field, payload)
        self.assertEqual(payload['events'], ['start'])

    async def asyncSetUp(self):
        from spiritscout.agents.master.contracts import MasterContext
        from spiritscout.blackboard import Blackboard, ConvergenceEngine
        from spiritscout.core.audit import AuditLogger

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bb = Blackboard(self.root / 'bb.db')
        self.addCleanup(self.bb.close)
        self.master = MasterAgent(MasterContext(
            bus=SimpleNamespace(), blackboard=self.bb, convergence=ConvergenceEngine(self.bb),
            gateway=SimpleNamespace(), policy=SimpleNamespace(mode=RunMode.CTF, guard=None),
            agents={}, ring=RingLedger(), audit=AuditLogger(self.root / 'audit.jsonl'),
            tactic_map={'CTF-WEB': (AgentType.CTF_WEB, 'ctf_solve'),
                        'CTF-REVERSE': (AgentType.CTF_REVERSE, 'ctf_solve')},
            extra={'competition_context': {'challenges': [{'id': 'c1', 'title': 'fixture'}]},
                   'user_inbox': [], 'dialogue_history': []}))
        self.master._INVESTIGATION_INTERVAL = .001

    async def run_master(self, mode=RunMode.CTF):
        from spiritscout.core.models import Authorization, Scope

        return await self.master.run(Authorization(auth_id='continuous-test', mode=mode,
                                                   scope=Scope(local_analysis=True)), 'local://fixture')

    def save_task(self, task, status):
        from spiritscout.core.models import BlackboardLayer

        task.status = status
        self.bb.write(BlackboardLayer.TASK_STATE, task.task_id, {
            'task': task.model_dump(mode='json'),
            'routes': [{'route_id': f'{task.task_id}-route', 'name': 'solve', 'status': status.value}]},
            updated_by='fixture')

    async def test_blocked_research_can_get_support_without_ending_original_investigation(self):
        support_started = asyncio.Event()
        runs = []
        async def solve(task):
            runs.append(task)
            self.save_task(task, TaskStatus.RUNNING)
            if task.agent_type == AgentType.CTF_WEB:
                self.master.ctx.ring.record_discovery(task.task_id, {'key': 'shape',
                    'basis': '请求形状与源码不一致，当前路线无法区分解释', 'state': 'blocked', 'source': 'agent_self_report'})
                await support_started.wait()
            else:
                support_started.set()
            self.save_task(task, TaskStatus.DONE)
        self.master.ctx.agents = {kind: SimpleNamespace(run=solve)
                                  for kind in (AgentType.CTF_WEB, AgentType.CTF_REVERSE)}
        async def decide(state, progress, events, feed):
            if not state['tasks_dispatched']:
                return {'action': 'continue', 'reason': '建立当前假设', 'dag_nodes': [
                    {'tactic': 'CTF-WEB', 'title': '研究入口', 'challenge_id': 'c1',
                     'reasoning_effort': 'high', 'max_routes': 2}]}
            if len(state['tasks_dispatched']) == 1:
                self.assertTrue(progress['tasks'], '原任务仍在运行时即可增派')
                return {'action': 'continue', 'reason': '源码分析可区分两个假设', 'dag_nodes': [
                    {'tactic': 'CTF-REVERSE', 'title': '比较请求解析', 'challenge_id': 'c1'}]}
            return {'action': 'wait' if progress['tasks'] else 'finish', 'reason': '保留原主线直到获得结果'}
        self.master._llm_investigation = AsyncMock(side_effect=decide)
        self.master._run_segment = AsyncMock(side_effect=AssertionError('普通CTF不进入轮次循环'))
        self.master._user_chat_watch = AsyncMock(side_effect=AssertionError('不再额外启动一条用户规划通道'))
        result = await asyncio.wait_for(self.run_master(), 2)
        self.assertEqual(len(runs), 2)
        self.assertEqual(runs[0].reasoning_effort, 'high')
        self.assertEqual(runs[0].max_routes, 2)
        self.assertEqual(result['execution_style'], 'continuous')
        self.assertEqual(result['rounds_executed'], 0)
        self.assertEqual(result['round_views'], [])
        self.assertTrue(all(node['status'] == 'done' for node in result['dag_nodes']))
        self.assertLessEqual(self.master._llm_investigation.await_count, 4)
        self.master._run_segment.assert_not_awaited()
        self.master._user_chat_watch.assert_not_awaited()

    async def test_waiting_does_not_repeat_planning_and_user_reply_uses_same_decision(self):
        from spiritscout.gateway.world_state import record_user_statement

        called = asyncio.Event()
        async def decide(state, progress, events, feed):
            called.set()
            if feed:
                self.assertEqual(feed[0]['text'], '结束这次调查')
                return {'action': 'finish', 'reason': '用户要求结束', 'reply': '已结束这次调查。'}
            return {'action': 'wait', 'reason': '等待可以验证的新输入'}
        self.master._llm_investigation = AsyncMock(side_effect=decide)
        pending = asyncio.create_task(self.run_master())
        try:
            await asyncio.wait_for(called.wait(), 1)
            await asyncio.sleep(.025)
            self.assertEqual(self.master._llm_investigation.await_count, 1, '无变化不会重新总结或规划')
            message = {'kind': 'message', 'text': '结束这次调查', 'statement_id': 'stop-message'}
            record_user_statement(self.bb, message)
            self.master.ctx.extra['user_inbox'].append(message)
            result = await asyncio.wait_for(pending, 1)
            self.assertEqual(self.master._llm_investigation.await_count, 2)
            self.assertEqual(result['stop_reason'], '用户要求结束')
            self.assertEqual(self.master.ctx.extra['user_inbox'], [])
            self.assertEqual(self.master.ctx.extra['dialogue_history'][-1]['content'], '已结束这次调查。')
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)

    async def test_user_change_during_planning_prevents_old_branch_dispatch(self):
        from spiritscout.gateway.world_state import record_user_statement

        started, release = asyncio.Event(), asyncio.Event()
        runs = []
        async def solve(task):
            runs.append(task.payload['node_title'])
            self.save_task(task, TaskStatus.DONE)
        self.master.ctx.agents = {AgentType.CTF_WEB: SimpleNamespace(run=solve)}
        count = 0
        async def decide(state, progress, events, feed):
            nonlocal count
            count += 1
            if count == 1:
                started.set()
                await release.wait()
                title = '过时方案'
            elif count == 2:
                title = '按新要求分析'
            else:
                return {'action': 'finish', 'reason': '已处理当前目标'}
            return {'action': 'continue', 'reason': title, 'reply': title, 'dag_nodes': [
                {'tactic': 'CTF-WEB', 'title': title, 'challenge_id': 'c1'}]}
        self.master._llm_investigation = AsyncMock(side_effect=decide)
        pending = asyncio.create_task(self.run_master())
        try:
            await asyncio.wait_for(started.wait(), 1)
            message = {'kind': 'message', 'statement_id': 'new-input', 'text': '按新要求分析'}
            record_user_statement(self.bb, message)
            self.master.ctx.extra['user_inbox'].append(message)
            release.set()
            await asyncio.wait_for(pending, 1)
            self.assertEqual(runs, ['按新要求分析'])
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)

    async def test_cancel_preserves_original_history_and_clears_running_task_state(self):
        from spiritscout.core.models import BlackboardLayer

        started, cleaned = asyncio.Event(), asyncio.Event()
        tasks = []
        async def solve(task):
            tasks.append(task)
            self.save_task(task, TaskStatus.RUNNING)
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaned.set()
        self.master.ctx.agents = {AgentType.CTF_WEB: SimpleNamespace(run=solve)}
        self.master._llm_investigation = AsyncMock(return_value={'action': 'continue', 'reason': '保留现场研究',
            'dag_nodes': [{'tactic': 'CTF-WEB', 'title': '研究当前证据', 'challenge_id': 'c1'}]})
        pending = asyncio.create_task(self.run_master())
        await asyncio.wait_for(started.wait(), 1)
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assertTrue(cleaned.is_set())
        saved = self.bb.read(BlackboardLayer.TASK_STATE, tasks[0].task_id)
        self.assertEqual(saved['task']['status'], 'cancelled')
        self.assertEqual(saved['routes'][0]['status'], 'cancelled')

    async def test_failed_worker_is_terminal_in_task_and_route_state(self):
        from spiritscout.core.models import BlackboardLayer

        tasks = []
        async def solve(task):
            tasks.append(task)
            self.save_task(task, TaskStatus.RUNNING)
            raise RuntimeError('fixture worker failed')
        self.master.ctx.agents = {AgentType.CTF_WEB: SimpleNamespace(run=solve)}
        async def decide(state, progress, events, feed):
            if not state['tasks_dispatched']:
                return {'action': 'continue', 'reason': '检查现有证据', 'dag_nodes': [
                    {'tactic': 'CTF-WEB', 'title': '验证假设', 'challenge_id': 'c1'}]}
            self.assertEqual(progress['tasks'], [])
            return {'action': 'finish', 'reason': '执行环境失败，无法继续'}
        self.master._llm_investigation = AsyncMock(side_effect=decide)
        result = await asyncio.wait_for(self.run_master(), 1)
        saved = self.bb.read(BlackboardLayer.TASK_STATE, tasks[0].task_id)
        self.assertEqual(saved['task']['status'], 'failed')
        self.assertEqual(saved['routes'][0]['status'], 'failed')
        self.assertEqual(result['dag_nodes'][0]['status'], 'failed')

    async def test_user_scanner_control_is_applied_by_same_investigation_decision(self):
        control = SimpleNamespace(apply=AsyncMock(return_value={'ok': True}))
        self.master.ctx.extra['scan_controller'] = control
        self.master._llm_investigation = AsyncMock(return_value={
            'action': 'finish', 'reason': '按用户要求结束', 'scan_control': {'action': 'stop'}})
        await self.run_master()
        control.apply.assert_awaited_once_with({'action': 'stop'}, actor=self.master.agent_id)

    async def test_answer_completion_does_not_skip_pending_user_request(self):
        self.master._flag_hard_stop = Mock(return_value=True)
        self.master.ctx.extra['user_inbox'].append({'kind': 'message', 'text': '解释刚才的结果'})
        self.master._llm_investigation = AsyncMock(return_value={
            'action': 'finish', 'reason': '已答复用户', 'reply': '这是刚才结果的解释。'})
        result = await self.run_master()
        self.master._llm_investigation.assert_awaited_once()
        self.assertEqual(self.master.ctx.extra['user_inbox'], [])
        self.assertEqual(result['stop_reason'], '已答复用户')

    async def test_invalid_idle_recipient_reports_failure_without_silently_waiting(self):
        from spiritscout.core.exceptions import SpiritScoutError

        self.master.ctx.agents = {AgentType.CTF_WEB: SimpleNamespace()}
        self.master.ctx.extra['user_inbox'].append({'kind': 'message', 'text': '停止当前实验'})
        self.master._llm_investigation = AsyncMock(return_value={
            'action': 'wait', 'reason': '转达要求', 'reply': '已转达。',
            'steering': [{'agent': 'ctf_web', 'task_id': 'missing', 'hint': '停止'}]})
        with self.assertRaisesRegex(SpiritScoutError, '收件任务'):
            await asyncio.wait_for(self.run_master(), 1)
        self.assertTrue(self.master.ctx.extra['user_inbox'], '指导失败不能消费用户请求')
        self.assertEqual(self.master.ctx.extra['dialogue_history'], [], '不能宣称已转达')

    async def test_competition_cli_catalog_dispatches_real_ids_without_rounds_or_second_listing(self):
        import json

        from spiritscout.competition import catalog
        from spiritscout.tools.journal import ExecutionJournal
        from spiritscout.tools.spec import ToolResult

        self.master.ctx.policy.mode = RunMode.COMPETITION
        self.master.ctx.extra.update(run_mode='competition', mode_prompt='开放评测',
                                     competition_context={'challenges': []})
        journal = ExecutionJournal(self.bb, self.root, 'cli-bootstrap')
        worker = object.__new__(CTFBaseAgent)
        worker.agent_id, worker.agent_type = 'cli-bootstrap', AgentType.CTF_WEB
        worker.ctx = SimpleNamespace(mode=RunMode.COMPETITION, blackboard=self.bb, audit=self.master.ctx.audit)
        dispatched = []
        async def solve(task):
            self.save_task(task, TaskStatus.RUNNING)
            if task.agent_type == AgentType.CTF_WEB:
                path = self.root / 'observed-list.json'
                path.write_text(json.dumps({'result': [{'challengeId': 'external-42', 'name': '实际题面',
                                                       'body': '原始描述不可丢失', 'attachments': ['fixture.bin']}]}))
                journal.begin('observed-list', 'sandbox_exec', 'list', 'safe')
                journal.transition('observed-list', 'succeeded', result=ToolResult(tool='sandbox_exec', ok=True))
                outcome = await worker._run_tool_call_inner(task, SimpleNamespace(route_id='bootstrap'), {}, {
                    'name': 'competition_catalog', 'arguments': {
                        'action': 'import', 'source_file': path.name, 'items_path': 'result', 'base_version': 0,
                        'fields': {'id': 'challengeId', 'title': 'name', 'description': 'body', 'attachments': 'attachments'},
                        'complete': True, 'expected_total': 1, 'evidence_refs': ['observed-list'],
                        'handoff': 'CLI 已确认能力和当前评测身份，列题完成；无需再次登录或启动。'}})
                self.assertTrue(outcome.ok, outcome.text)
            else:
                dispatched.append(task)
            self.save_task(task, TaskStatus.DONE)
        self.master.ctx.agents = {kind: SimpleNamespace(run=solve)
                                  for kind in (AgentType.CTF_WEB, AgentType.CTF_REVERSE)}
        async def decide(state, progress, events, feed):
            context = self.master._competition_context()
            if not context['challenges']:
                return {'action': 'continue', 'reason': '按用户指定 CLI 建立题库', 'dag_nodes': [
                    {'tactic': 'CTF-WEB', 'title': '平台能力和目录接入'}]}
            if not dispatched and len(state['tasks_dispatched']) < 2:
                return {'action': 'continue', 'reason': '真实题号可直接派工', 'dag_nodes': [
                    {'tactic': 'CTF-REVERSE', 'title': '读取附件求解', 'challenge_id': 'external-42'}]}
            return {'action': 'wait' if progress['tasks'] else 'finish', 'reason': '夹具交付已完成'}
        self.master._llm_investigation = AsyncMock(side_effect=decide)
        self.master._run_segment = AsyncMock(side_effect=AssertionError('不进入复盘循环'))
        self.master._user_chat_watch = AsyncMock(side_effect=AssertionError('不启动重复聊天决策'))
        result = await asyncio.wait_for(self.run_master(RunMode.COMPETITION), 2)
        self.assertEqual(result['execution_style'], 'continuous')
        self.assertEqual(len(dispatched), 1)
        self.assertEqual(dispatched[0].payload['challenge']['id'], 'external-42')
        self.assertEqual(dispatched[0].payload['challenge']['description'], '原始描述不可丢失')
        self.assertIn('无需再次登录', dispatched[0].payload['platform_handoff']['context'])
        self.assertEqual(catalog.header(self.bb)['total'], 1)
        self.assertLessEqual(self.master._llm_investigation.await_count, 4)

    async def test_http_platform_investigation_keeps_async_provisioning_and_immediate_refill(self):
        import json

        import httpx

        from spiritscout.ctf.platform import PlatformAdapter, parse_platform_profile
        from tests.test_platform_adapter import PROFILE, _challenge

        first_started, second_starting, release_second = asyncio.Event(), asyncio.Event(), asyncio.Event()
        third_started = asyncio.Event()
        calls = []
        async def handle(request):
            calls.append(request.url.path)
            if request.url.path.endswith('/challenges'):
                return httpx.Response(200, json={'data': {'challenges': [_challenge(cid) for cid in ['c1','c2','c3']]}})
            body = json.loads(request.content) if request.content else {}
            if request.url.path.endswith('/start') and body.get('unique_code') == 'c2':
                second_starting.set()
                await release_second.wait()
            return httpx.Response(200, json={'container_addr': 'http://fixture.box'})
        adapter = PlatformAdapter(parse_platform_profile({**PROFILE, 'limits': {'max_active': 2}}), continuous=True)
        adapter._client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        self.addAsyncCleanup(adapter.aclose)
        listed = await adapter.list_challenges()
        self.master.ctx.policy.mode = RunMode.COMPETITION
        self.master.ctx.extra.update(run_mode='competition', mode_prompt='开放评测', platform=adapter,
                                     competition_context={'challenges': listed})
        async def solve(task):
            cid = task.payload['challenge']['id']
            self.save_task(task, TaskStatus.RUNNING)
            if cid == 'c1':
                first_started.set()
            elif cid == 'c2':
                await asyncio.wait_for(third_started.wait(), 1)
            else:
                third_started.set()
            adapter._listed[cid]['is_completed'] = True
            adapter._update_progress(list(adapter._listed.values()))
            self.save_task(task, TaskStatus.DONE)
        self.master.ctx.agents = {AgentType.CTF_WEB: SimpleNamespace(run=solve)}
        async def decide(state, progress, events, feed):
            if not state['tasks_dispatched']:
                return {'action':'continue','reason':'依据实际列表派工','dag_nodes':[
                    {'tactic':f'CTF-WEB@{cid}','title':cid,'challenge_id':cid} for cid in ['c1','c2','c3']]}
            return {'action':'finish' if all(row.status == TaskStatus.DONE for row in TaskDAG.from_dict(state['dag']).all_nodes()) else 'wait',
                    'reason':'保留在途现场直到完成'}
        self.master._llm_investigation = AsyncMock(side_effect=decide)
        self.master._run_segment = AsyncMock(side_effect=AssertionError('HTTP平台也不回到轮次循环'))
        pending = asyncio.create_task(self.run_master(RunMode.COMPETITION))
        try:
            await asyncio.wait_for(second_starting.wait(), 1)
            await asyncio.wait_for(first_started.wait(), 1)
            self.assertFalse(release_second.is_set(), '首题开工不等待第二个慢容器')
            release_second.set()
            result = await asyncio.wait_for(pending, 2)
            self.assertTrue(third_started.is_set(), '名额释放后补位不等待另一题收尾')
            self.assertEqual(result['execution_style'], 'continuous')
            self.assertTrue(all(row['status'] == 'done' for row in result['dag_nodes']))
            self.master._run_segment.assert_not_awaited()
        finally:
            release_second.set()
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)

    async def test_http_investigation_explicit_deferral_stops_worker_before_releasing_and_refilling(self):
        import json

        import httpx

        from spiritscout.ctf.platform import PlatformAdapter, parse_platform_profile
        from tests.test_platform_adapter import PROFILE, _challenge

        cleaned, replacement = asyncio.Event(), asyncio.Event()
        closes = []
        async def handle(request):
            if request.url.path.endswith('/challenges'):
                return httpx.Response(200, json={'data': {'challenges': [_challenge(cid) for cid in ['c1','c2']]}})
            body = json.loads(request.content) if request.content else {}
            if request.url.path.endswith('/close'):
                cid = body.get('unique_code')
                if cid == 'c1':
                    self.assertTrue(cleaned.is_set(), '释放现场前必须等待原执行者清理')
                closes.append(cid)
            return httpx.Response(200, json={'container_addr': 'http://fixture.box'})
        adapter = PlatformAdapter(parse_platform_profile({**PROFILE, 'limits': {'max_active': 1}}), continuous=True)
        adapter._client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        self.addAsyncCleanup(adapter.aclose)
        listed = await adapter.list_challenges()
        self.master.ctx.policy.mode = RunMode.COMPETITION
        self.master.ctx.extra.update(run_mode='competition', mode_prompt='开放评测', platform=adapter,
                                     competition_context={'challenges': listed})
        async def solve(task):
            self.save_task(task, TaskStatus.RUNNING)
            if task.payload['challenge']['id'] == 'c1':
                self.master.ctx.ring.record_discovery(task.task_id, {'key':'blocked','basis':'夹具缺少必要输入'})
                try:
                    await asyncio.Event().wait()
                finally:
                    cleaned.set()
            else:
                self.assertIn('c1', closes)
                replacement.set()
                self.save_task(task, TaskStatus.DONE)
        self.master.ctx.agents = {AgentType.CTF_WEB: SimpleNamespace(run=solve)}
        async def decide(state, progress, events, feed):
            if not state['tasks_dispatched']:
                return {'action':'continue','reason':'按实际清单派工','dag_nodes':[
                    {'tactic':f'CTF-WEB@{cid}','title':cid,'challenge_id':cid} for cid in ['c1','c2']]}
            if any(task['challenge']['id'] == 'c1' for task in progress['tasks']):
                return {'action':'continue','reason':'明确暂停并释放夹具现场','defer_challenges':[
                    {'id':'c1','reason':'缺少输入，保留记录后处理下一项','release_instance':True}]}
            return {'action':'finish' if replacement.is_set() else 'wait','reason':'等待替补任务实际交付'}
        self.master._llm_investigation = AsyncMock(side_effect=decide)
        result = await asyncio.wait_for(self.run_master(RunMode.COMPETITION), 2)
        self.assertTrue(replacement.is_set())
        self.assertEqual(result['dag_nodes'][0]['status'], 'cancelled')
        self.assertEqual(result['dag_nodes'][1]['status'], 'done')

    async def test_user_change_during_provisioning_prevents_launching_old_task(self):
        from spiritscout.gateway.world_state import record_user_statement

        async def provision(challenge):
            record_user_statement(self.bb, {'kind':'message','text':'停止对原题派工','statement_id':'new-scope'})
            return {**challenge, 'url':'http://fixture.box'}
        self.master.ctx.extra['platform'] = SimpleNamespace(
            continuous=False, owns=lambda cid: True, ensure_instance=provision)
        dag = TaskDAG()
        node = dag.add_node('CTF-WEB', '旧授权下的任务', meta={'challenge':{'id':'c1'}})
        dispatch = Mock()
        result = await self.master._meta_plan({'target':'local://fixture','round_no':0,'dag':dag.to_dict(),
            '_dispatch_user_revision':self.master._user_input_revision()}, dispatch_only=True,
            live_dag=dag, on_dispatch=dispatch)
        dispatch.assert_not_called()
        self.assertEqual(result['tasks_dispatched'], [])
        self.assertEqual(dag.get(node.node_id).status, TaskStatus.CANCELLED)

    async def test_new_user_message_does_not_wait_for_obsolete_planning_to_finish(self):
        from spiritscout.gateway.world_state import record_user_statement

        started, cancelled = asyncio.Event(), asyncio.Event()
        async def decide(state, progress, events, feed):
            if not feed:
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()
            return {'action':'finish','reason':'已按最新要求结束','reply':'已收到最新要求并结束本次调查。'}
        self.master._llm_investigation = AsyncMock(side_effect=decide)
        pending = asyncio.create_task(self.run_master())
        try:
            await asyncio.wait_for(started.wait(), 1)
            message = {'kind':'message','text':'结束调查','statement_id':'urgent'}
            record_user_statement(self.bb, message)
            self.master.ctx.extra['user_inbox'].append(message)
            await asyncio.wait_for(pending, 1)
            self.assertTrue(cancelled.is_set())
            self.assertEqual(self.master._llm_investigation.await_count, 2)
            self.assertEqual(self.master.ctx.extra['user_inbox'], [])
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
