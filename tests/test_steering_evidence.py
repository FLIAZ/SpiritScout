"""督导识别摘要及来源，进度数字和投递状态不消耗新一轮模型调用。"""
from __future__ import annotations

import asyncio
import copy
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from spiritscout.agents.master.agent import MasterAgent
from spiritscout.agents.master.evidence import InvestigationFeedback, SupervisionGate
from spiritscout.agents.ring import RingLedger
from spiritscout.blackboard import Blackboard
from spiritscout.core.models import BlackboardLayer


class SteeringEvidenceTests(unittest.IsolatedAsyncioTestCase):
    def test_hint_cannot_apply_after_its_explicit_evidence_version_changes(self):
        from spiritscout.core.exceptions import SpiritScoutError

        with tempfile.TemporaryDirectory() as folder:
            bb = Blackboard(Path(folder) / 'bb.db')
            self.addCleanup(bb.close)
            bb.write(BlackboardLayer.TOPOLOGY, 'boundary', {'conditions': '仅测试一个输入'})
            master = object.__new__(MasterAgent)
            master.agent_id = 'master'
            master.ctx = SimpleNamespace(blackboard=bb, audit=Mock())
            decision = {'hints': [{'task_id': 'active', 'hint': '核对原先排除的范围',
                                   'evidence_refs': ['topology:boundary@1']}]}
            self.assertEqual(len(master._mentor_outputs(decision, [{'task_id': 'active'}], [])[1]), 1)
            bb.write(BlackboardLayer.TOPOLOGY, 'boundary', {'conditions': '发现相反观察，旧条件失效'})
            with self.assertRaises(SpiritScoutError):
                master._mentor_outputs(decision, [{'task_id': 'active'}], [])
            self.assertEqual(bb.read_versioned(BlackboardLayer.TOPOLOGY, 'boundary')[1], 2)

    def test_plain_public_progress_survives_later_steps_and_ring_restore_without_fact_promotion(self):
        from spiritscout.ctf.agents import CTFBaseAgent

        worker = object.__new__(CTFBaseAgent)
        worker.ctx = self.master.ctx
        self.master.ctx.ring.bind_blackboard(self.bb)
        task, route = SimpleNamespace(task_id='student'), SimpleNamespace(route_id='route')
        first = {'turn': 1, 'text': '收到真实浏览器回连，原先“没有公网出口”的解释已不成立。'}
        worker._record_public_progress(task, route, {}, first)
        for turn in range(2, 40):
            worker._record_public_progress(task, route, {}, {'turn': turn, 'text': f'继续检查条件 {turn}'})
        worker._record_public_progress(task, route, {}, first)
        records = self.master.ctx.ring.research_updates_for(['student'])
        self.assertEqual(len(records), 39, '重复保存不新增，后续普通步骤不淘汰关键纠正')
        self.assertIn(first['text'], [row['text'] for row in records.values()])
        self.assertTrue(all(row['assessment'] == 'unverified' for row in records.values()))
        self.assertEqual(self.master.ctx.ring.research_updates_for(['another-task']), {})
        restored = RingLedger()
        restored.bind_blackboard(self.bb)
        self.assertEqual(restored.research_updates_for(['student']), records)

    def test_substantive_accepted_feedback_is_visible_even_with_pending_instruction(self):
        ring = self.master.ctx.ring
        gate = SupervisionGate()
        instruction = ring.steer('ctf_web', '依据旧前提选择方向', task_id='t')
        self.assertFalse(gate.ready(self.digest(0, ''), None, ring, milestones_only=True, guidance_only=True))
        correction = '已收到回连，不是通道不通。' + '原始对照与过滤条件。' * 100 + '关键证据位于尾部。'
        ring.steering_feedback('ctf_web', task_id='t', route_id='r', instruction_id=instruction,
                               status='accepted', detail=correction)
        digest = self.digest(.2, '继续自主研究')
        self.assertTrue(gate.ready(digest, None, ring, milestones_only=True, guidance_only=True))
        self.assertEqual(digest['tasks'][0]['steering'][0]['feedback']['t|r']['detail'], correction)
        self.assertFalse(gate.ready(digest, None, ring, milestones_only=True, guidance_only=True),
                         '同一回执不会触发主控循环')

    def test_execution_feedback_without_self_reporting_coalesces_and_keeps_repeated_work_visible(self):
        from spiritscout.tools.invocation import ExecutionScope
        from spiritscout.tools.journal import ExecutionJournal
        from spiritscout.tools.spec import ToolResult

        journal = ExecutionJournal(self.bb, Path(self.folder.name), 'feedback')
        journal.result = Mock(wraps=journal.result)
        feedback = InvestigationFeedback(interval=30)
        start = feedback.reviewed_at
        digest = self.digest(.1, '只说自然语言，没有发现元数据')
        def record(identifier):
            journal.begin(identifier, 'http_probe', 'same-request', 'safe', scope=ExecutionScope(task_id='t'))
            journal.transition(identifier, 'succeeded', result=ToolResult(tool='http_probe', ok=True,
                stdout='同一响应', parsed={'status_code': 200, 'body_sha256': 'same-body'}))
        record('one')
        self.assertFalse(feedback.poll(digest, journal, now=start + 1), '合并结果，不按工具次数调用主控')
        record('two')
        self.assertTrue(feedback.poll(digest, journal, now=start + 31))
        signal = digest['tasks'][0]['execution_feedback']
        self.assertEqual(signal['completed_calls'], 2)
        self.assertEqual(signal['same_request_results'], 1)
        self.assertEqual([row['invocation_id'] for row in signal['recent_results']], ['one', 'two'])
        feedback.consumed()
        for _ in range(10):
            self.assertFalse(feedback.poll(self.digest(1.0, '换一个说法'), journal, now=start + 100))
        self.assertEqual(journal.result.call_count, 2, '未变化的执行不反复解密结果')
        for index in range(8):
            record(f'repeat-{index}')
            self.assertFalse(feedback.poll(self.digest(1.0, '继续尝试'), journal,
                                           now=feedback.reviewed_at + 31), '同一问题已交给老师，不按时间重复打扰')
            feedback.consumed()
        self.assertEqual(journal.result.call_count, 10, '执行记录仍完整读取，不丢弃重复工作证据')
        feedback.settled(changed=False)
        self.assertEqual(feedback.interval, 60, '没有调整时合并更多回执，避免新增一条逐工具复盘链')
        feedback.settled(changed=False)
        self.assertEqual(feedback.interval, 120)
        feedback.settled(changed=True)
        self.assertEqual(feedback.interval, 30)

    def test_fresh_output_does_not_hide_repeated_operation_but_background_waits_stay_quiet(self):
        from spiritscout.tools.invocation import ExecutionScope
        from spiritscout.tools.journal import ExecutionJournal
        from spiritscout.tools.spec import ToolResult

        for tool, expected in (('fixture_read', True), ('task_wait', False)):
            with self.subTest(tool=tool):
                journal = ExecutionJournal(self.bb, Path(self.folder.name), tool)
                feedback = InvestigationFeedback(interval=30)
                start = feedback.reviewed_at
                # 每个分支独立任务，避免上一案例的执行进入当前采样。
                digest = {'tasks': [{'task_id': tool, '_supervision': []}]}
                for index, elapsed in enumerate((1, 31)):
                    identifier = f'{tool}-{index}'
                    journal.begin(identifier, tool, 'same-input', 'safe', scope=ExecutionScope(task_id=tool))
                    journal.transition(identifier, 'succeeded', result=ToolResult(tool=tool, ok=True,
                        stdout=f'有新时间戳的输出 {elapsed}'))
                    attention = feedback.poll(digest, journal, now=start + elapsed)
                self.assertEqual(attention, expected)
                if expected:
                    self.assertEqual(digest['tasks'][0]['execution_feedback']['assistance_reasons'], ['repeated_operation'])
                    self.assertTrue(digest['tasks'][0]['execution_feedback']['recent_results'][-1]['new_result_shape'])

    def test_different_experiments_with_same_output_stay_autonomous_and_new_blockage_can_wake_teacher(self):
        from spiritscout.tools.invocation import ExecutionScope
        from spiritscout.tools.journal import ExecutionJournal
        from spiritscout.tools.spec import ToolResult

        journal = ExecutionJournal(self.bb, Path(self.folder.name), 'independent')
        feedback = InvestigationFeedback(interval=30)
        start = feedback.reviewed_at
        def record(index, action, elapsed):
            journal.begin(str(index), 'fixture_read', action, 'safe', scope=ExecutionScope(task_id='t'))
            journal.transition(str(index), 'succeeded', result=ToolResult(tool='fixture_read', ok=True, stdout='same shape'))
            return feedback.poll(self.digest(.1, '自主验证'), journal, now=start + elapsed)
        for index in range(8):
            self.assertFalse(record(index, f'input-{index}', 1 + 31 * index),
                             '不同输入的正常实验不因返回相似或时间过去而打扰学生')
        self.assertTrue(record(8, 'input-7', 280), '明确重复同一操作可以触发诊断')
        feedback.consumed()
        self.assertFalse(record(9, 'input-7', 320), '同一阻塞已诊断，不反复调用老师')
        self.assertFalse(record(10, 'new-condition', 360), '新实验先独立执行')
        self.assertTrue(record(11, 'new-condition', 400), '新的独立阻塞仍可触发，不是每任务只能指导一次')

    def test_toolless_solver_steps_are_visible_without_inventing_discoveries(self):
        feedback = InvestigationFeedback(interval=30)
        snapshot = self.digest(.1, '模型只输出口述计划')
        snapshot['tasks'][0]['_supervision'][0]['steps_executed'] = 1
        self.assertFalse(feedback.poll(snapshot, None, now=feedback.reviewed_at), '先让学生独立思考')
        snapshot['tasks'][0]['_supervision'][0]['steps_executed'] = 2
        self.assertTrue(feedback.poll(snapshot, None, now=feedback.reviewed_at + 31))
        signal = snapshot['tasks'][0]['execution_feedback']
        self.assertEqual(signal['completed_steps'], 2)
        self.assertEqual(signal['completed_calls'], 0)
        self.assertNotIn('discoveries', signal)
        feedback.consumed()
        self.assertFalse(feedback.poll(snapshot, None, now=feedback.reviewed_at + 60))

    async def test_shared_supervisor_observes_plan_evidence_changes_without_student_reporting(self):
        from spiritscout.agents.master.dag import TaskDAG
        from spiritscout.core.models import TaskStatus

        self.bb.write(BlackboardLayer.ASSET, 'source', {'value': 'first'})
        dag = TaskDAG()
        node = dag.add_node('VERIFY', '核对当前条件', meta={
            'investigation_contract': {'evidence_refs': ['asset:source@1']}})
        node.task_ids = ['t']
        dag.mark(node.node_id, TaskStatus.RUNNING)
        self.master.agent_id = 'master'
        self.master._active_research_dag = dag
        self.master._STEER_INTERVAL = .001
        observed, stable = asyncio.Event(), asyncio.Event()
        polls = 0
        base_snapshot = self.digest(.1, '自主研究中')
        def digest(*args, **kwargs):
            nonlocal polls
            polls += 1
            if polls > 6:
                stable.set()
            return copy.deepcopy(base_snapshot)
        self.master._progress_digest = Mock(side_effect=digest)
        async def inspect(snapshot, decisions):
            self.assertIn(node.node_id, snapshot['plan_evidence_changes'])
            observed.set()
            return []
        self.master._llm_steer = AsyncMock(side_effect=inspect)
        self.bb.write(BlackboardLayer.ASSET, 'source', {'value': 'second'})
        watcher = asyncio.create_task(self.master._steering_watch(['t']))
        try:
            await asyncio.wait_for(observed.wait(), 1)
            await asyncio.wait_for(stable.wait(), 1)
            self.assertEqual(self.master._llm_steer.await_count, 1)
            self.assertEqual(len(self.master.ctx.ring.hints_for('t')), 1)
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)

    def test_positive_milestones_do_not_request_teaching_but_explicit_blockers_do(self):
        gate = SupervisionGate()
        snapshot = self.digest(.1, '新的响应支持当前假设')
        snapshot['tasks'][0]['discoveries'] = [{'key': 'observation', 'state': 'supported'}]
        snapshot['tasks'][0]['_supervision'][0]['findings'] = [{'observed': 'new-response'}]
        self.assertFalse(gate.ready(snapshot, None, None, milestones_only=True, guidance_only=True))
        snapshot['tasks'][0]['_supervision'][0]['blockers'] = [{'reason': '无法解释协议行为'}]
        self.assertTrue(gate.ready(snapshot, None, None, milestones_only=True, guidance_only=True))
        self.assertFalse(gate.ready(snapshot, None, None, milestones_only=True, guidance_only=True))

    async def test_ctf_supervises_milestones_and_handoffs_without_per_tool_model_calls(self):
        gate = SupervisionGate()
        digest = {'tasks': [{'task_id': 't', 'agent': 'ctf_web', 'routes': [],
                            'executions': [{'execution_status': 'succeeded', 'result_digest': 'first'}]}]}
        ring = RingLedger()
        self.assertFalse(gate.ready(digest, None, ring, milestones_only=True))
        digest['tasks'][0]['executions'][0]['result_digest'] = 'another tool result'
        self.assertFalse(gate.ready(digest, None, ring, milestones_only=True))
        digest['tasks'][0]['discoveries'] = [{'key': 'new-condition', 'text': '网关改变了请求形状'}]
        self.assertTrue(gate.ready(digest, None, ring, milestones_only=True))
        self.assertFalse(gate.ready(digest, None, ring, milestones_only=True))
        digest['completed_tasks'] = [{'task_id': 'source-audit', 'handoff': {'remaining_unknowns': ['stage3']}}]
        self.assertTrue(gate.ready(digest, None, ring, milestones_only=True))
        self.assertFalse(gate.ready(digest, None, ring, milestones_only=True))

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.bb = Blackboard(Path(self.folder.name) / 'bb.db')
        self.addCleanup(self.bb.close)
        self.master = object.__new__(MasterAgent)
        self.master.ctx = SimpleNamespace(blackboard=self.bb, audit=Mock(), ring=RingLedger(), extra={})

    def digest(self, progress, note):
        self.bb.write(BlackboardLayer.TASK_STATE, 't', {
            'task': {'status': 'running', 'agent_type': 'ctf_web'},
            'routes': [{'route_id': 'r', 'name': 'solve', 'status': 'running',
                        'progress': progress, 'notes': [note]}]})
        return self.master._progress_digest(['t'], include_supervision=True)

    async def watch(self, snapshots, steering=None):
        checked = asyncio.Event()
        reads = 0
        def digest(ids, **kwargs):
            nonlocal reads
            result = snapshots[min(reads, len(snapshots) - 1)]
            reads += 1
            if reads > len(snapshots) + 3:
                checked.set()
            return result
        self.master._STEER_INTERVAL = .001
        self.master._progress_digest = digest
        self.master._llm_steer = AsyncMock(side_effect=steering) if steering else AsyncMock(return_value=[])
        watcher = asyncio.create_task(self.master._steering_watch(['t']))
        try:
            await asyncio.wait_for(checked.wait(), 1)
            return self.master._llm_steer.await_count
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)

    async def test_metric_and_version_changes_do_not_retrigger_supervision(self):
        first = self.digest(.1, '正在核对入口响应')
        second = self.digest(.2, '正在核对入口响应')
        self.assertNotEqual(first['tasks'][0]['blackboard_ref'], second['tasks'][0]['blackboard_ref'])
        self.assertEqual(await self.watch([first, second]), 0)

    async def test_changed_summary_tail_stays_readable_without_triggering_supervision(self):
        first = self.digest(.1, 'x' * 600 + '未确认')
        second = self.digest(.2, 'x' * 600 + '已出现新响应')
        route = first['tasks'][0]['routes'][0]
        self.assertEqual(len(route['notes'][0]), 500)
        self.assertEqual(route['notes_view']['kind'], 'agent_summary')
        self.assertTrue(route['notes_view']['partial'])
        self.assertEqual(route['notes'], second['tasks'][0]['routes'][0]['notes'])
        self.assertNotEqual(route['notes_view']['digest'], second['tasks'][0]['routes'][0]['notes_view']['digest'])
        ref = second['tasks'][0]['blackboard_ref']
        record, version = self.bb.read_versioned(BlackboardLayer(ref['layer']), ref['record_id'])
        self.assertEqual(version, ref['version'])
        self.assertTrue(record['routes'][0]['notes'][0].endswith('新响应'))
        self.assertEqual(await self.watch([first, second]), 0)

    def test_actual_result_changes_blockers_and_pending_feedback_gate_calls(self):
        from spiritscout.tools.invocation import ExecutionScope
        from spiritscout.tools.journal import ExecutionJournal
        from spiritscout.tools.spec import ToolResult

        journal = ExecutionJournal(self.bb, Path(self.folder.name), 'supervision')
        gate = SupervisionGate()
        digest = self.digest(.1, '正在验证')
        self.assertFalse(gate.ready(digest, journal, self.master.ctx.ring))
        def record(identifier, status=200, body='same', cookie='session=one'):
            journal.begin(identifier, 'http_probe', 'same-request', 'safe', scope=ExecutionScope(task_id='t'))
            journal.transition(identifier, 'succeeded', result=ToolResult(tool='http_probe', ok=True,
                stdout='元数据和保存路径每次都变化 '+identifier,
                parsed={'status_code': status, 'body_sha256': body, 'final_url': 'https://fixture.test/',
                        'body_path': identifier, 'headers': {'date': identifier, 'set-cookie': cookie}}))
        record('one')
        self.assertTrue(gate.ready(digest, journal, self.master.ctx.ring))
        record('two')
        self.assertFalse(gate.ready(self.digest(.9, '新回合文案'), journal, self.master.ctx.ring))
        instruction = self.master.ctx.ring.steer('ctf_web', '验证新证据', task_id='t')
        record('three', body='changed')
        for status in ('delivered', 'accepted'):
            self.master.ctx.ring.steering_feedback('ctf_web', task_id='t', route_id='r',
                instruction_id=instruction, status=status)
            self.assertFalse(gate.ready(digest, journal, self.master.ctx.ring))
        self.master.ctx.ring.steering_feedback('ctf_web', task_id='t', route_id='r',
            instruction_id=instruction, status='completed')
        self.assertTrue(gate.ready(digest, journal, self.master.ctx.ring), '反馈后消费等待期间的新证据')
        self.assertFalse(gate.ready(digest, journal, self.master.ctx.ring))
        record('four', body='changed', cookie='session=two')
        self.assertTrue(gate.ready(digest, journal, self.master.ctx.ring), '相同正文的新会话状态不能被去重')
        digest['tasks'][0]['_supervision'][0]['blockers'] = [{'type': 'authentication_required'}]
        self.assertTrue(gate.ready(digest, journal, self.master.ctx.ring))
        self.assertFalse(gate.ready(digest, journal, self.master.ctx.ring))
        digest['tasks'][0]['_supervision'][0]['blockers'] = []
        self.assertTrue(gate.ready(digest, journal, self.master.ctx.ring), '解除阻塞也是实际状态变化')

    async def test_notes_do_not_trigger_but_fresh_results_are_not_round_limited(self):
        snapshots = []
        for index in range(6):
            snapshot = self.digest(index / 10, str(index))
            snapshot['tasks'][0]['executions'] = [{'tool_name': 'sandbox_exec', 'params_digest': 'same',
                'execution_status': 'succeeded', 'exit_code': 0, 'result_digest': str(index)}]
            snapshots.append(snapshot)
        self.assertEqual(await self.watch(snapshots), 6, '所有真实新结果均可继续触发，不设固定轮数上限')

    async def test_pending_other_task_does_not_block_independent_supervision(self):
        self.master.ctx.ring.steer('ctf_web', '等待执行', task_id='t')
        pending = self.digest(.1, '等待')
        pending['tasks'][0]['executions'] = [{'tool_name': 'shell', 'params_digest': 'one',
            'execution_status': 'failed', 'result_digest': 'blocked'}]
        independent = {**pending, 'tasks': [*pending['tasks'], {
            'task_id': 'other', 'agent': 'ctf_web', 'routes': [],
            'executions': [{'tool_name': 'shell', 'params_digest': 'two',
                            'execution_status': 'succeeded', 'result_digest': 'new'}]}]}
        self.assertEqual(await self.watch([pending, independent]), 1)

    async def test_instruction_arriving_during_model_wait_is_not_overwritten(self):
        snapshot = self.digest(.1, '结果已产生')
        snapshot['tasks'][0]['executions'] = [{'tool_name': 'read', 'execution_status': 'succeeded',
                                              'result_digest': 'new'}]
        async def decide(*args):
            self.master.ctx.ring.steer('ctf_web', '用户新要求', task_id='t')
            return [{'agent': 'ctf_web', 'task_id': 't', 'hint': '迟到的督导建议'}]
        self.assertEqual(await self.watch([snapshot], steering=decide), 1)
        self.assertEqual(self.master.ctx.ring.steering_for('ctf_web', task_id='t')['hint'], '用户新要求')

    async def test_local_sdk_replay_reduces_calls_and_preserves_prefix_usage_and_cache(self):
        from spiritscout.config.settings import GatewayConfig, ModelEntry
        from spiritscout.core.audit import NullAuditLogger
        from spiritscout.gateway import ModelGateway, ModelRegistry

        requests = []
        async def serve(reader, writer):
            try:
                header = await reader.readuntil(b'\r\n\r\n')
                size = next(int(line.split(b':', 1)[1]) for line in header.split(b'\r\n')
                            if line.lower().startswith(b'content-length:'))
                request = json.loads(await reader.readexactly(size))
                requests.append(request)
                model = {'id': 'fixture', 'created': 1, 'model': 'fixture'}
                content = ('{"action":"wait","reason":"等待下一项实际结果"}'
                           if any('ROLE: investigation' in str(m.get('content', '')) for m in request['messages'])
                           else '{"steering":[]}')
                for message in reversed(request['messages']):
                    if message.get('role') != 'user':
                        continue
                    try:
                        payload = json.loads(message.get('content') or '{}')
                    except (TypeError, ValueError):
                        continue
                    questions = (payload.get('snapshot') or {}).get('guidance_requests') if isinstance(payload, dict) else None
                    if questions:
                        content = json.dumps({'action': 'wait', 'reason': '给出一个提示后由学生自行验证',
                            'guidance_answers': [{'request_id': questions[0]['id'], 'hint': '先区分响应来源再选择实验。'}]}, ensure_ascii=False)
                        break
                message = {'role': 'assistant', 'content': content}
                usage = {'prompt_tokens': 100, 'completion_tokens': 10, 'total_tokens': 110,
                         'prompt_tokens_details': {'cached_tokens': 80}}
                if request.get('stream'):
                    chunk = {**model, 'object': 'chat.completion.chunk'}
                    events = [
                        {**chunk, 'choices': [{'index': 0, 'delta': message, 'finish_reason': None}]},
                        {**chunk, 'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]},
                        {**chunk, 'choices': [], 'usage': usage},
                    ]
                    data = (''.join('data: ' + json.dumps(event) + '\n\n' for event in events)
                            + 'data: [DONE]\n\n').encode()
                    content_type = b'text/event-stream'
                else:
                    data = json.dumps({**model, 'object': 'chat.completion', 'usage': usage,
                        'choices': [{'index': 0, 'message': message, 'finish_reason': 'stop'}]}).encode()
                    content_type = b'application/json'
                writer.write(b'HTTP/1.1 200 OK\r\nContent-Type: ' + content_type
                             + b'\r\nContent-Length: ' + str(len(data)).encode()
                             + b'\r\nConnection: close\r\n\r\n' + data)
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()
        server = await asyncio.start_server(serve, '127.0.0.1', 0)
        snapshots = []
        for index in range(12):
            snapshot = self.digest(index / 12, f'第 {index} 轮说明')
            if index >= 1:
                snapshot['tasks'][0]['executions'] = [{'tool_name': 'http_probe', 'params_digest': 'same',
                    'execution_status': 'succeeded', 'result_digest': 'first' if index < 5 else 'changed'}]
            if index >= 9:
                snapshot['tasks'][0]['_supervision'][0]['blockers'] = [{'type': 'authentication_required'}]
            snapshots.append(snapshot)
        original = copy.deepcopy(snapshots)
        measured = []
        try:
            port = server.sockets[0].getsockname()[1]
            for optimized in (False, True):
                master = object.__new__(MasterAgent)
                gateway = ModelGateway(ModelRegistry([ModelEntry(model='fixture', provider='openai_compatible',
                    base_url=f'http://127.0.0.1:{port}/v1', api_key='local-fixture')]), GatewayConfig(max_retries=0))
                master.agent_id = 'master-fixture'
                master.ctx = SimpleNamespace(gateway=gateway, audit=NullAuditLogger(), ring=RingLedger(),
                    extra={}, blackboard=self.bb)
                master._world_state = lambda: {}
                master._scanner_context = lambda: {}
                master._mission = lambda: '按当前证据决定是否需要介入'
                master._system_prompt = lambda: '稳定的主控职责与工具契约'
                gate = SupervisionGate()
                start = len(requests)
                for snapshot in snapshots:
                    if not optimized or gate.ready(snapshot, None, master.ctx.ring):
                        self.assertEqual(await master._llm_steer(snapshot), [])
                measured.append((gateway.budget, requests[start:]))
            old, new = measured
            self.assertEqual([len(item[1]) for item in measured], [12, 3])
            self.assertEqual([item[0].used_tokens for item in measured], [1320, 330])
            self.assertEqual([item[0].cache_snapshot()['hit_rate'] for item in measured], [.8, .8])
            self.assertEqual(old[1][0]['messages'][0], new[1][0]['messages'][0], '保留同一 system 缓存前缀')
            self.assertTrue(all(call['call_status'] == 'completed' and call['sdk_attempts'] == 1
                                for budget, _ in measured for call in budget.call_log))
            self.assertNotIn('_supervision', str(requests), '本地触发信号不能膨胀模型输入')
            self.assertEqual(snapshots, original, '去重不改写真实现场与任务状态')
            # 新的持续调查也经真实 SDK/HTTP 验证请求追加与服务端用量计入。
            from spiritscout.agents.master.dag import TaskDAG
            from spiritscout.core.models import RunMode

            gateway = ModelGateway(ModelRegistry([ModelEntry(model='fixture', provider='openai_compatible',
                base_url=f'http://127.0.0.1:{port}/v1', api_key='local-fixture')]), GatewayConfig(max_retries=0))
            gateway.config.compact_decision_patches = True
            master.ctx.gateway = gateway
            master.ctx.policy = SimpleNamespace(mode=RunMode.CTF)
            master.ctx.tactic_map = {}
            master.ctx.extra['execution_style'] = 'continuous'
            state = {'target': 'fixture', 'dag': TaskDAG().to_dict()}
            start = len(requests)
            for index, snapshot in enumerate((snapshots[1], snapshots[-1])):
                for number in range(index * 8, (index + 1) * 8):
                    master.ctx.ring.record_research_update('t', 'route', {
                        'turn': number, 'text': f'已有研究说明 {number}：条件尚未完成验证，不能提升为事实。'})
                decision = await master._llm_investigation(state, snapshot, ['execution_results'], [])
                self.assertEqual(decision['action'], 'wait')
            sent = requests[start:]
            self.assertEqual(len(sent), 2)
            self.assertEqual(sent[0]['messages'], sent[1]['messages'][:len(sent[0]['messages'])])
            self.assertEqual(gateway.budget.used_tokens, 220)
            self.assertEqual(gateway.budget.cache_snapshot()['hit_rate'], .8)
            self.assertNotIn('_supervision', str(sent))
            self.assertIn('research_by_route_v1', str(sent))
            self.assertIn('已有研究说明 15', str(sent[-1]), '新增说明经真实 SDK 请求体到达端点')
            teacher = object.__new__(MasterAgent)
            teacher.ctx, teacher.agent_id = master.ctx, 'teacher-fixture'
            for name in ('_mission', '_scanner_context', '_world_state', '_system_prompt'):
                setattr(teacher, name, getattr(master, name))
            request = {'id': 'question-fixture', 'task_id': 't', 'question': '不能区分两个假设',
                       'tried': '已有对照结果相同', 'evidence_refs': [], 'status': 'pending'}
            start = len(requests)
            answer = await teacher._llm_investigation(state, {'tasks': [{'task_id': 't',
                'assistance_requests': [request]}], 'completed_tasks': []}, ['guidance_requested'], [])
            self.assertEqual(answer['guidance_answers'][0]['request_id'], request['id'])
            self.assertEqual(len(requests) - start, 1, '真实 SDK 一次请求完成求助答复，不增加解析重试')
            self.assertEqual(gateway.budget.used_tokens, 330)
        finally:
            server.close()
            await server.wait_closed()


if __name__ == '__main__':
    unittest.main()
