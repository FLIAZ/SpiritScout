"""督导任务隔离、指令持续可见与执行回执闭环。"""
from __future__ import annotations

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from spiritscout.agents.master.agent import MasterAgent
from spiritscout.agents.ring import RingLedger
from spiritscout.agents.sub.base import RoutePlan
from spiritscout.core.models import AgentType, RunMode, Task
from spiritscout.ctf.agents import CTFBaseAgent, _ToolOutcome
from spiritscout.gateway.context import compact_json


class SteeringRoutingTests(unittest.TestCase):
    def test_same_agent_tasks_keep_distinct_instructions(self) -> None:
        ring = RingLedger()
        for tid in ('a-05', 'a-13', 'a-17'):
            ring.steer('ctf_web', f'仅处理 {tid}', task_id=tid)
        for tid in ('a-05', 'a-13', 'a-17'):
            records = ring.steerings_for('ctf_web', task_id=tid)
            self.assertEqual([r['hint'] for r in records], [f'仅处理 {tid}'])
        self.assertIsNone(ring.steering_for('ctf_web', task_id='next'))
        self.assertEqual(ring.steerings_for('ctf_misc', task_id='a-13'), [])
        self.assertEqual(len(ring.snapshot()['task_steering']), 3)

    def test_feedback_is_scoped_and_old_instruction_is_rejected(self) -> None:
        audit = Mock()
        ring = RingLedger(audit)
        ring.steer('ctf_web', '定向读取证据', task_id='t1')
        rec = ring.steering_for('ctf_web', task_id='t1')
        args = dict(task_id='t1', route_id='r1', instruction_id=rec['id'])
        self.assertFalse(ring.steering_feedback('ctf_web', **{**args, 'task_id': 't2'},
                                               status='completed'))
        self.assertTrue(ring.steering_feedback('ctf_web', **args, status='accepted', detail='先读取证据'))
        ring.steering_feedback('ctf_web', **args, status='delivered')
        current = ring.steering_for('ctf_web', task_id='t1')
        self.assertEqual(current['feedback']['t1|r1']['status'], 'accepted')
        self.assertEqual(rec['feedback'], {})
        ring.steer('ctf_web', '更新后的指令', task_id='t1', supersedes=[rec['id']])
        self.assertFalse(ring.steering_feedback('ctf_web', **args, status='completed'))

    def test_master_rejects_ambiguous_or_wrong_recipient(self) -> None:
        master = object.__new__(MasterAgent)
        master.agent_id = 'master'
        master.ctx = SimpleNamespace(audit=Mock())
        tasks = [{'agent': 'ctf_web', 'task_id': 't1'},
                 {'agent': 'ctf_web', 'task_id': 't2'},
                 {'agent': 'ctf_misc', 'task_id': 't3'}]
        result = master._target_steering([
            {'agent': 'ctf_web', 'hint': '歧义指令'},
            {'agent': 'ctf_web', 'task_id': 't3', 'hint': '错误收件人'},
            {'agent': 'ctf_web', 'task_id': 't1', 'hint': '只读 t1 的证据'},
            {'agent': 'ctf_web', 'task_id': 't2', 'hint': '只读 t2 的证据'},
        ], tasks)
        self.assertEqual([r['task_id'] for r in result], ['t1', 't2'])

    def test_src_supervision_waits_for_pending_instruction_or_explicitly_supersedes(self) -> None:
        audit = Mock()
        ring = RingLedger(audit)
        old_id = ring.steer('js_reverse', '先提取当前页面脚本', task_id='t1')
        ring.steering_feedback(
            'js_reverse', task_id='t1', route_id='r1',
            instruction_id=old_id, status='accepted', detail='正在提取')
        master = object.__new__(MasterAgent)
        master.agent_id = 'master'
        master.ctx = SimpleNamespace(audit=audit, ring=ring)
        tasks = [{'agent': 'js_reverse', 'task_id': 't1'}]

        blocked = master._target_steering([{
            'agent': 'js_reverse', 'task_id': 't1',
            'hint': '继续分析同一登录页'}], tasks)
        replaced = master._target_steering([{
            'agent': 'js_reverse', 'task_id': 't1',
            'hint': '新证据显示入口变更，改查新脚本',
            'supersedes': [old_id]}], tasks)

        self.assertEqual(blocked, [])
        self.assertEqual(replaced[0]['supersedes'], [old_id])

    def test_terminal_steering_feedback_allows_next_instruction(self) -> None:
        ring = RingLedger()
        old_id = ring.steer('recon', '确认站点基线', task_id='t1')
        ring.steering_feedback(
            'recon', task_id='t1', route_id='r1', instruction_id=old_id,
            status='blocked', detail='目标不可达')
        master = object.__new__(MasterAgent)
        master.agent_id = 'master'
        master.ctx = SimpleNamespace(audit=Mock(), ring=ring)

        result = master._target_steering([{
            'agent': 'recon', 'task_id': 't1', 'hint': '改查已保存响应'}],
            [{'agent': 'recon', 'task_id': 't1'}])

        self.assertEqual(len(result), 1)

    def test_context_projection_keeps_all_recipients_and_feedback(self) -> None:
        protected = {
            'active_tasks': [{'task_id': f'task-{i}', 'agent': 'ctf_web'} for i in range(3)],
            'steering_status': {'task-1': {'status': 'blocked', 'detail': '缺少实际源码'}},
            '灵枢当前指令': [{'id': 'steer-1', 'hint': '先读取已保存的完整响应'}],
        }
        result = json.loads(compact_json({**protected, 'old_output': '旧数据' * 5000}, 300))
        for key, value in protected.items():
            self.assertEqual(result[key], value)


class SteeringExecutionTests(unittest.IsolatedAsyncioTestCase):
    async def test_instruction_wait_is_task_scoped_and_does_not_lose_early_delivery(self):
        ring = RingLedger()
        old = ring.steer('ctf_web', '既有指导', task_id='t1')
        wait = asyncio.create_task(ring.wait_for_steering('ctf_web', task_id='t1', seen_ids={old}))
        await asyncio.sleep(0)
        ring.steer('ctf_web', '另一题', task_id='t2')
        await asyncio.sleep(0)
        self.assertFalse(wait.done())
        ring.steer('ctf_web', '本题新指导', task_id='t1')
        await asyncio.wait_for(wait, 1)
        await asyncio.wait_for(ring.wait_for_steering('ctf_web', task_id='t1', seen_ids={old}), 1)
        self.assertEqual(ring._instruction_waiters, {})

    async def test_instruction_during_model_generation_prevents_stale_tool_execution(self):
        agent, state, task, route, plan = self._solver()
        async def respond(*args, **kwargs):
            agent.ctx.ring.steer('ctf_web', '用户已更换目标，先停止旧作业', task_id=task.task_id)
            return self._reply([{'id': 'stale', 'name': 'shell', 'arguments': {
                'command': 'echo old-target', 'action': 'analysis'}}])
        agent.ctx.gateway.chat.side_effect = respond
        agent._tool_sandbox = AsyncMock()
        await agent._solve_turn(task, route, plan)
        agent._tool_sandbox.assert_not_awaited()
        result = next(m for m in state['messages'] if m.get('tool_call_id') == 'stale')
        self.assertIn('未执行', result['content'])
        self.assertNotIn('_normal_observation', result, '未执行提案不能成为目标观察')

    async def test_ctf_plan_revision_blocks_old_tool_and_old_toolless_conclusion(self):
        for native, paused in ((True, False), (False, False), (True, True), (False, True)):
            with self.subTest(native=native, paused=paused):
                agent, state, task, route, plan = self._solver()
                entered, released = asyncio.Event(), asyncio.Event()
                gates = 0
                def revise():
                    task.payload['plan_revision'] = 1
                    task.payload['investigation_contract'] = {'success_criteria': '复核新样本条件'}
                async def wait():
                    nonlocal gates
                    gates += 1
                    if gates == 2:
                        entered.set()
                        await released.wait()
                if paused:
                    agent.ctx.pause_gate = SimpleNamespace(wait=wait)
                async def respond(*args, **kwargs):
                    if not paused:
                        revise()
                    response = self._reply([{'id': 'old-plan', 'name': 'shell', 'arguments': {'code': 'old'}}] if native else [])
                    response.content = '旧判据下的完成结论'
                    return response
                agent.ctx.gateway.chat.side_effect = respond
                agent._tool_sandbox = AsyncMock()
                if paused:
                    pending = asyncio.create_task(agent._solve_turn(task, route, plan))
                    await asyncio.wait_for(entered.wait(), 1)
                    revise()
                    released.set()
                    outcome = await asyncio.wait_for(pending, 1)
                else:
                    outcome = await agent._solve_turn(task, route, plan)
                agent._tool_sandbox.assert_not_awaited()
                self.assertFalse(state.get('concluded', False))
                self.assertEqual(outcome.progress_delta, 0.0)
                if native:
                    result = next(m for m in state['messages'] if m.get('tool_call_id') == 'old-plan')
                    self.assertIn('未执行', result['content'])
                else:
                    self.assertIn('复核新样本条件', str(state['messages']))

    async def test_all_modes_keep_complete_public_exploration_contract_under_context_pressure(self):
        from spiritscout.gateway.progress import EXPLORATION_PROGRESS_GUIDANCE
        from spiritscout.tools.invocation import ExecutionScope, current_execution_scope

        for mode in (RunMode.SRC, RunMode.CTF, RunMode.AWDP, RunMode.COMPETITION):
            with self.subTest(mode=mode):
                agent, _, task, route, _ = self._solver()
                agent.ctx.mode = mode
                agent.enable_llm_planning = True
                agent._system_prompt = Mock(return_value='系统约束')
                agent._world_state = Mock(return_value={})
                agent.ctx.blackboard = None
                decision = {'progress': '目前仅有站点地址，先核实实际入口和题面。',
                            'exploration': {'intent': '理解目标场景', 'attempt': '读取入口', 'state': 'running'}}
                agent.ctx.gateway.chat.return_value = SimpleNamespace(
                    content=json.dumps(decision, ensure_ascii=False), tool_calls=[], finish_reason='stop')
                token = current_execution_scope.set(ExecutionScope(task_id=task.task_id,
                    route_id=route.route_id, turn=1))
                try:
                    result = await agent._llm_chat_json(role='verify',
                        user_obj={'observations': '旧观察' * 5000}, task=task,
                        max_user_chars=300, _allow_ask=False)
                finally:
                    current_execution_scope.reset(token)
                self.assertEqual(result, decision)
                agent.ctx.gateway.chat.assert_awaited_once()
                sent = agent.ctx.gateway.chat.call_args.args[0]
                payload = json.loads(next(m['content'] for m in sent if m['role'] == 'user'))['snapshot']
                self.assertEqual(payload['exploration_display'], EXPLORATION_PROGRESS_GUIDANCE)
                progress = next(c.args[2] for c in agent.ctx.audit.log.call_args_list if c.args[0] == 'agent.progress')
                self.assertEqual(progress['task_id'], task.task_id)
                self.assertEqual(progress['exploration']['intent'], '理解目标场景')

    async def test_stateless_decisions_do_not_consume_another_tasks_instruction(self) -> None:
        agent, state, task, route, plan = self._solver()
        agent.enable_llm_planning = True
        agent._system_prompt = Mock(return_value='系统约束')
        agent._world_state = Mock(return_value={})
        agent.ctx.blackboard = None
        agent.ctx.gateway.chat.return_value = SimpleNamespace(
            content='{}', tool_calls=[], finish_reason='stop')
        agent.ctx.ring.steer('ctf_web', '任务一当前指令', task_id='t1')
        agent.ctx.ring.steer('ctf_web', '任务二当前指令', task_id='t2')
        other = task.model_copy(update={'task_id': 't2'})
        for current in (task, other, task):
            result = await agent._llm_chat_json(
                role='verify', user_obj={}, task=current, _allow_ask=False)
            self.assertEqual(result, {})
            sent = agent.ctx.gateway.chat.call_args.args[0]
            payload = json.loads([m for m in sent if m['role'] == 'user'][0]['content'])['snapshot']
            self.assertEqual(payload['灵枢当前指令'][0]['task_id'], current.task_id)

    def _solver(self, *, first_turn: bool = False) -> tuple:
        agent = object.__new__(CTFBaseAgent)
        agent.agent_id = 'web-test'
        agent.agent_type = AgentType.CTF_WEB
        agent.direction = 'web'
        agent.flag_manager = None
        state = {'messages': [] if first_turn else [
            {'role': 'system', 'content': '系统约束'}, {'role': 'user', 'content': '题面'}],
            'seed': [], 'observations': [], 'flags': [], 'concluded': False, 'stall': '',
            'turn': 0, 'llm_failures': 0, 'empty_streak': 0, 'system_initialized': not first_turn,
            'fetches': {}, 'empty_replies': 0,
            'peer_seen': {'site': [], 'notes': 0, 'concl': 0, 'flags': []}}
        agent.cache = SimpleNamespace(get=lambda ns, key: state if key.startswith('inv|') else None,
                                      put=Mock())
        agent.ctx = SimpleNamespace(
            audit=Mock(), ring=RingLedger(), journal=None, builtin_ctx={},
            blackboard=SimpleNamespace(write=Mock(), read=Mock(return_value=None)),
            gateway=SimpleNamespace(chat=AsyncMock()))
        agent._inv_bootstrap = AsyncMock(return_value=(0, ''))
        agent._seed_messages = lambda task, route, plan, st: st['messages'].extend([
            {'role': 'system', 'content': '系统约束'}, {'role': 'user', 'content': '题面'}])
        task = Task(task_id='t1', task_type='ctf_solve', target='http://fixture.test',
                    agent_type=AgentType.CTF_WEB, payload={'challenge': {'id': 'c1'}})
        route = SimpleNamespace(name='solve', route_id='r1')
        plan = RoutePlan(name='solve', strategy='', steps=[{'action': 'investigate'}])
        return agent, state, task, route, plan

    @staticmethod
    def _reply(calls: list) -> SimpleNamespace:
        return SimpleNamespace(content='按任务指令处理', tool_calls=calls, finish_reason='tool_calls')

    async def test_first_turn_delivers_only_own_instruction_and_runs_changed_action(self) -> None:
        agent, state, task, route, plan = self._solver(first_turn=True)
        ring = agent.ctx.ring
        ring.steer('ctf_web', '读取本任务保存的完整响应，再报告证据', task_id='t1')
        own = ring.steering_for('ctf_web', task_id='t1')
        ring.steer('ctf_web', '别题才需要重新登录', task_id='t2')
        agent.ctx.gateway.chat.return_value = self._reply([
            {'id': 'ack', 'name': 'steering_feedback', 'arguments': {
                'instruction_id': own['id'], 'status': 'accepted', 'detail': '先读取保存文件'}},
            {'id': 'execute', 'name': 'shell', 'arguments': {
                'command': 'cat saved_response.txt', 'action': 'analysis'}}])
        agent._tool_sandbox = AsyncMock(return_value=_ToolOutcome(
            ok=True, note='读取完整响应', text='实际证据'))
        await agent._solve_turn(task, route, plan)
        sent = agent.ctx.gateway.chat.call_args.args[0]
        self.assertIn(own['hint'], sent[-1]['content'])
        self.assertNotIn('别题才需要重新登录', json.dumps(sent, ensure_ascii=False))
        agent._tool_sandbox.assert_awaited_once()
        self.assertEqual(agent._tool_sandbox.call_args.args[-1]['command'], 'cat saved_response.txt')
        status = ring.steering_for('ctf_web', task_id='t1')['feedback']['t1|r1']
        self.assertEqual(status['status'], 'accepted')
        self.assertFalse(any('灵枢当前任务指令' in m.get('content', '') for m in state['messages']))

    async def test_unfinished_instruction_persists_and_feedback_reaches_master(self) -> None:
        agent, state, task, route, plan = self._solver()
        ring = agent.ctx.ring
        ring.steer('ctf_web', '确认入口失效的证据后反馈', task_id='t1')
        own = ring.steering_for('ctf_web', task_id='t1')
        agent.ctx.gateway.chat.return_value = self._reply([{
            'id': 'ack', 'name': 'steering_feedback', 'arguments': {
                'instruction_id': own['id'], 'status': 'blocked', 'detail': '实例入口返回失效'}}])
        await agent._solve_turn(task, route, plan)
        await agent._solve_turn(task, route, plan)
        for call in agent.ctx.gateway.chat.call_args_list:
            self.assertIn(own['hint'], call.args[0][-1]['content'])
        master = object.__new__(MasterAgent)
        master.ctx = SimpleNamespace(
            ring=ring, extra={}, blackboard=SimpleNamespace(read=lambda layer, tid: {
                'task': {**task.model_dump(mode='json'), 'status': 'running'}, 'routes': []}))
        progress = master._progress_digest(['t1'])
        self.assertEqual(progress['tasks'][0]['steering'][0]['feedback']['t1|r1']['status'], 'blocked')
        ring.steering_feedback('ctf_web', task_id='t1', route_id='r1',
                               instruction_id=own['id'], status='completed', detail='已报告证据')
        self.assertEqual(agent._active_steering(task, route), [])
        self.assertEqual(len(agent._active_steering(task, SimpleNamespace(route_id='r2'))), 1)

    async def test_issuing_instructions_does_not_retrigger_supervision_without_progress(self) -> None:
        master = object.__new__(MasterAgent)
        master.ctx = SimpleNamespace(audit=Mock(), ring=RingLedger())
        master._STEER_INTERVAL = 0.001
        checked = asyncio.Event()
        reads = 0

        def digest(ids: list, **kwargs) -> dict:
            nonlocal reads
            reads += 1
            if reads > 5:
                checked.set()
            return {'tasks': [{'agent': 'ctf_web', 'task_id': 't1', 'routes': [],
                               'executions': [{'tool_name': 'read', 'execution_status': 'succeeded', 'result_digest': 'fresh'}],
                               'steering': master.ctx.ring.steerings_for('ctf_web', task_id='t1')}]}

        master._progress_digest = digest
        master._llm_steer = AsyncMock(return_value=[{
            'agent': 'ctf_web', 'task_id': 't1', 'hint': '先读取证据'}])
        watcher = asyncio.create_task(master._steering_watch(['t1']))
        try:
            await asyncio.wait_for(checked.wait(), 1)
            master._llm_steer.assert_awaited_once()
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)

    async def test_generic_json_executor_reads_own_hints_and_rejects_proposal_after_plan_revision(self):
        agent, _, task, _, _ = self._solver()
        agent.enable_llm_planning = True
        agent._system_prompt = Mock(return_value='系统约束')
        agent._world_state = Mock(return_value={})
        agent.ctx.blackboard = None
        agent.ctx.mode = RunMode.COMPETITION
        agent.ctx.tools = SimpleNamespace(call=AsyncMock())
        agent.ctx.ring.advise(task.task_id, '核对新样本条件')
        agent.ctx.ring.advise('other-task', '不应串入的提示')
        captured = []
        async def respond(messages, **kwargs):
            captured.append(messages)
            if len(captured) == 1:
                task.payload['plan_revision'] = 1
                task.payload['investigation_contract'] = {'success_criteria': '独立样本复现'}
                return SimpleNamespace(content=json.dumps({'local_tool': {'name': 'task_wait', 'arguments': {}}}))
            return SimpleNamespace(content='{"status":"completed"}')
        agent.ctx.gateway.chat = AsyncMock(side_effect=respond)
        result = await agent._llm_chat_json('verify', {}, task=task, _allow_ask=False)
        self.assertEqual(result['status'], 'completed')
        agent.ctx.tools.call.assert_not_awaited()
        self.assertEqual(len(captured), 2)
        self.assertIn('核对新样本条件', str(captured[0]))
        self.assertNotIn('不应串入的提示', str(captured))
        self.assertIn('独立样本复现', str(captured[1]))

    async def test_generic_json_executor_discards_tool_proposal_after_new_instruction(self):
        agent, _, task, _, _ = self._solver()
        agent.enable_llm_planning = True
        agent._system_prompt = Mock(return_value='系统约束')
        agent._world_state = Mock(return_value={})
        agent.ctx.blackboard = None
        agent.ctx.mode = RunMode.COMPETITION
        agent.ctx.tools = SimpleNamespace(call=AsyncMock())
        count = 0
        async def respond(*args, **kwargs):
            nonlocal count
            count += 1
            if count == 1:
                agent.ctx.ring.steer('ctf_web', '停止旧实验，按新要求处理', task_id=task.task_id)
                return SimpleNamespace(content=json.dumps({'local_tool': {'name': 'task_wait', 'arguments': {}}}))
            return SimpleNamespace(content='{"status":"completed"}')
        agent.ctx.gateway.chat = AsyncMock(side_effect=respond)
        result = await agent._llm_chat_json('verify', {}, task=task, _allow_ask=False)
        self.assertEqual(result['status'], 'completed')
        agent.ctx.tools.call.assert_not_awaited()
        self.assertEqual(count, 2)

    async def test_generic_json_wait_wakes_for_own_instruction_and_cleans_waiter(self):
        agent, _, task, _, _ = self._solver()
        agent.enable_llm_planning = True
        agent._system_prompt = Mock(return_value='系统约束')
        agent._world_state = Mock(return_value={})
        agent.ctx.blackboard = None
        agent.ctx.mode = RunMode.COMPETITION
        entered, cancelled = asyncio.Event(), asyncio.Event()
        async def wait(*args, **kwargs):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        agent.ctx.tools = SimpleNamespace(call=AsyncMock(side_effect=wait))
        agent.ctx.gateway.chat = AsyncMock(side_effect=[
            SimpleNamespace(content='{"local_tool":{"name":"task_wait","arguments":{}}}'),
            SimpleNamespace(content='{"status":"completed"}')])
        pending = asyncio.create_task(agent._llm_chat_json('verify', {}, task=task, _allow_ask=False))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            agent.ctx.ring.steer('ctf_web', '停止本任务等待并读取新要求', task_id=task.task_id)
            result = await asyncio.wait_for(pending, 1)
            self.assertEqual(result['status'], 'completed')
            self.assertTrue(cancelled.is_set())
            self.assertFalse(agent.ctx.ring._instruction_waiters)
            self.assertIn('停止本任务等待', str(agent.ctx.gateway.chat.call_args.args[0]))
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
