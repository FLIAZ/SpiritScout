"""正常模式：发布证据和完成确认均成功才结束，失败不能留下可误确认的答案。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from spiritscout.agents.sub.base import SubAgentContext
from spiritscout.blackboard import Blackboard
from spiritscout.core.audit import NullAuditLogger
from spiritscout.core.models import BlackboardLayer, RunMode, Task
from spiritscout.ctf.agents import CTFBaseAgent
from spiritscout.ctf.flags import FlagManager
from spiritscout.tools.invocation import ExecutionScope
from spiritscout.tools.journal import ExecutionJournal
from spiritscout.tools.registry import AgentToolView, ToolRegistry
from spiritscout.tools.spec import ToolResult


class NormalAnswerCompletionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bb = Blackboard(self.root / 'bb.db')
        self.addAsyncCleanup(self.bb.aclose)
        self.flags = FlagManager(local_only=True, store_path=self.root / 'flags.json')
        self.journal = ExecutionJournal(self.bb, self.root, 'run')
        self.journal.begin('observed', 'sandbox_exec', 'digest', 'never', scope=ExecutionScope(task_id='solve'))
        self.journal.transition('observed', 'succeeded', result=ToolResult(tool='sandbox_exec', ok=True, stdout='answer-from-evidence'))
        ctx = SubAgentContext(mode=RunMode.CTF, bus=SimpleNamespace(), convergence=SimpleNamespace(),
            gateway=SimpleNamespace(config=SimpleNamespace(lightweight_local=False)),
            audit=NullAuditLogger(), builtin_ctx={}, blackboard=self.bb, policy=None,
            tools=ToolRegistry(SimpleNamespace(), journal=self.journal), journal=self.journal)
        self.agent = CTFBaseAgent(ctx, flag_manager=self.flags)
        self.assertIsInstance(self.agent.ctx.tools, AgentToolView)
        self.task = Task(task_id='solve', agent_type=self.agent.agent_type, task_type='ctf_solve',
                         target='', payload={'challenge': {'id': 'one'}})
        self.route = SimpleNamespace(name='analysis', route_id='analysis')
        self.agent._llm_chat_json = AsyncMock(return_value={
            'status': 'completed', 'scope': 'challenge', 'reason': '原始文本已核验',
            'missing': [], 'validation_scope': 'target'})
        self.args = {'answer': 'answer-from-evidence', 'evidence_refs': ['observed'], 'review': {
            'requirements': '恢复附件内的原始文本', 'derivation': '从解码输出定位文本',
            'validation': '重编码与原始字节一致', 'validation_evidence_refs': ['observed']}}

    async def record(self):
        return await self.agent._tool_record_answer(self.task, self.route, self.args)

    async def test_publication_failure_does_not_register_share_or_complete(self):
        for failure in ({'ok': False, 'error': 'bad reference'}, {}):
            with self.subTest(failure=failure), patch('spiritscout.blackboard.exchange.execute', return_value=failure):
                result = await self.record()
            self.assertFalse(result.ok)
            self.assertFalse(result.stop)
            self.assertEqual(self.flags.all(), [])
            self.assertFalse(self.flags.completed_ids())
            self.assertEqual(self.agent._shared_flags(self.task), [])
            self.assertFalse((self.root / 'flags.json').exists())
            finish = self.agent._tool_finish_challenge(self.task, {'answer_ids': [], 'reason': 'done'})
            self.assertFalse(finish.ok)

    async def test_real_blackboard_rejection_and_exception_leave_no_candidate(self):
        with patch.object(self.bb, 'write', side_effect=ValueError('cannot publish')):
            self.assertFalse((await self.record()).ok)
        with patch('spiritscout.blackboard.exchange.execute', side_effect=OSError('disk unavailable')):
            with self.assertRaises(OSError):
                await self.record()
        self.assertFalse(self.flags.all())
        self.assertFalse(self.flags.completed_ids())

    async def test_success_persists_and_repeated_completion_is_idempotent(self):
        result = await self.record()
        self.assertTrue(result.ok and result.stop)
        self.assertEqual(self.flags.completed_ids(), {'one'})
        restored = FlagManager(local_only=True, store_path=self.root / 'flags.json')
        self.assertEqual(restored.completed_ids(), {'one'})
        with patch('spiritscout.blackboard.exchange.execute') as publish:
            self.assertTrue((await self.record()).stop)
        publish.assert_not_called()
        self.assertEqual(len(self.flags.all()), 1)
        self.assertEqual(self.agent._llm_chat_json.await_count, 1)

    async def test_failed_confirmation_does_not_stop_and_can_retry_existing_answer(self):
        with patch.object(self.flags, 'confirm_complete', return_value=False):
            result = await self.record()
        self.assertFalse(result.ok or result.stop)
        self.assertEqual(len(self.flags.all()), 1)
        self.assertFalse(self.flags.completed_ids())
        self.assertTrue((await self.record()).stop)
        self.assertEqual(len(self.flags.all()), 1)
        self.assertEqual(self.agent._llm_chat_json.await_count, 1, '确认重试复用同一证据的目标核验')

    async def test_attachment_stage_completion_never_registers_a_challenge_answer(self):
        self.task.payload.update(mission='取得服务端每实例 secret',
                                 investigation_contract={'expected_information': '判断附件是否相关'})
        self.args['answer'] = '占位附件与题目无关'
        self.agent._llm_chat_json.return_value = {
            'status': 'completed', 'scope': 'task', 'reason': '附件分析已完成，主线仍需 secret',
            'missing': [], 'validation_scope': 'not_applicable'}
        result = await self.record()
        self.assertTrue(result.ok and result.stop)
        self.assertFalse(self.flags.all())
        self.assertFalse(self.flags.completed_ids())
        state = self.agent._inv_state(self.task, self.route)
        self.assertEqual(state['stage_handoff']['status'], 'completed')
        self.assertEqual(state['stage_handoff']['evidence_refs'], ['observed'])
        payload = self.agent._llm_chat_json.call_args.args[1]
        self.assertEqual(payload['mission'], '取得服务端每实例 secret')
        self.assertEqual(payload['stage_contract'], self.task.payload['investigation_contract'])

    async def test_local_success_remote_failure_remains_partial_but_local_only_goal_can_finish(self):
        self.task.target = 'https://cloud.example/challenge'
        self.task.payload['mission'] = '读取云端目标的 secret'
        self.journal.transition('observed', 'succeeded', result=ToolResult(tool='sandbox_exec', ok=True,
            stdout='local build: proof=synthetic-secret; cloud: first capability MISS, no output'))
        self.agent._llm_chat_json.return_value = {
            'status': 'partial', 'scope': 'challenge', 'reason': '仅本地合成值，云端尚无能力验证',
            'missing': ['云端首个失败边界的请求与输出条件尚未核对'], 'validation_scope': 'local'}
        result = await self.record()
        self.assertFalse(result.ok or result.stop)
        self.assertFalse(self.flags.all())
        self.assertIn('completion_assessment', result.metadata)
        self.task.payload['mission'] = '只验证本地机制并交付复现报告，不访问云端'
        self.agent._llm_chat_json.return_value = {
            'status': 'completed', 'scope': 'challenge', 'reason': '用户仅要求本地验证，报告及复现已核对',
            'missing': [], 'validation_scope': 'local'}
        self.assertTrue((await self.record()).stop)
        self.assertEqual(self.agent._llm_chat_json.await_count, 2)

    async def test_invalid_review_or_conflicting_missing_cannot_complete(self):
        for assessment in (None, {}, {'status': 'completed', 'scope': 'challenge', 'reason': '尚缺验证',
                                     'missing': ['目标实例'], 'validation_scope': 'unknown'}):
            with self.subTest(assessment=assessment):
                self.agent._llm_chat_json.return_value = assessment
                self.assertFalse((await self.record()).ok)
                self.assertFalse(self.flags.all())

    async def test_goal_or_evidence_changes_during_review_do_not_register(self):
        async def changed(*args, **kwargs):
            self.task.target = 'https://replacement.example/'
            return {'status': 'completed', 'scope': 'challenge', 'reason': '旧目标完成',
                    'missing': [], 'validation_scope': 'target'}
        self.agent._llm_chat_json.side_effect = changed
        self.assertFalse((await self.record()).ok)
        self.assertFalse(self.flags.all())

        async def failed(*args, **kwargs):
            self.journal.transition('observed', 'failed', result=ToolResult(tool='sandbox_exec', ok=False))
            return {'status': 'completed', 'scope': 'challenge', 'reason': '旧证据成功',
                    'missing': [], 'validation_scope': 'target'}
        self.agent._llm_chat_json.side_effect = failed
        self.assertFalse((await self.record()).ok)
        self.assertFalse(self.flags.all())

    def test_environment_identity_changes_with_target_even_with_same_challenge_or_handoff(self):
        for extra in ({}, {'platform_handoff': {'instance_provisioning': {'status': 'running'}}}):
            with self.subTest(extra=extra):
                self.task.payload.update(extra)
                self.task.target = 'https://old.example/'
                old = self.agent._tool_ctx(self.task)['_environment_id']
                self.task.target = 'https://new.example/'
                self.assertNotEqual(self.agent._tool_ctx(self.task)['_environment_id'], old)

    async def test_cached_review_invalidates_on_user_correction_or_changed_hidden_output(self):
        output = 'same-prefix-' * 150 + 'local only' + '-same-suffix' * 150
        self.journal.transition('observed', 'succeeded', result=ToolResult(tool='sandbox_exec', ok=True, stdout=output))
        with patch.object(self.flags, 'confirm_complete', return_value=False):
            self.assertFalse((await self.record()).ok)
        self.journal.transition('observed', 'succeeded', result=ToolResult(tool='sandbox_exec', ok=True,
            stdout=output.replace('local only', 'cloud MISS')))
        self.agent._llm_chat_json.return_value = {
            'status': 'partial', 'scope': 'challenge', 'reason': '云端证据尚未取得',
            'missing': ['实际目标验证'], 'validation_scope': 'local'}
        self.assertFalse((await self.record()).ok)
        self.assertEqual(self.agent._llm_chat_json.await_count, 2, '相同预览不能掩盖原始输出变化')
        self.bb.write(BlackboardLayer.TARGET_AUTH, 'user-context', {'mission': '现在必须在云端验证'})
        self.assertFalse((await self.record()).ok)
        self.assertEqual(self.agent._llm_chat_json.await_count, 3)

    async def test_user_correction_during_completion_review_is_not_lost(self):
        async def corrected(*args, **kwargs):
            self.bb.write(BlackboardLayer.TARGET_AUTH, 'user-context', {'mission': '补充：需要目标实例原始输出'})
            return {'status': 'completed', 'scope': 'challenge', 'reason': '按旧目标完成',
                    'missing': [], 'validation_scope': 'local'}
        self.agent._llm_chat_json.side_effect = corrected
        self.assertFalse((await self.record()).ok)
        self.assertFalse(self.flags.all())

    async def test_completion_material_preserves_environment_and_target_evidence(self):
        from spiritscout.ctf.answer_evidence import completion_material

        self.journal.begin('cloud', 'sandbox_exec', 'new', 'never',
            scope=ExecutionScope(task_id='solve', environment_id='actual-cloud-scope'),
            params={'command': 'read current target output'})
        self.journal.transition('cloud', 'succeeded', result=ToolResult(tool='sandbox_exec', ok=True,
            stdout='proof recovered from target response', parsed={'target_url': 'https://cloud.example/'}))
        row = completion_material(self.bb, self.journal, ['cloud'])[0]
        self.assertEqual(row['environment_id'], 'actual-cloud-scope')
        self.assertEqual(row['parameters'], {'command': 'read current target output'})
        self.assertEqual(row['preview'], 'proof recovered from target response\n\n')
        self.assertFalse(row['partial'])
        self.assertEqual(row['structured'], {'target_url': 'https://cloud.example/'})

    async def test_legacy_candidate_cannot_bypass_goal_review_via_finish(self):
        self.flags.multiple_answers = True
        for answer in ('stage report', 'local test'):
            self.flags.register(answer, challenge_id='one', found_by='legacy')
            self.flags.record_answer_evidence(answer, ['observed'], self.args['review'], challenge_id='one')
        result = self.agent._tool_finish_challenge(self.task, {
            'answer_ids': sorted(self.flags.answer_ids('one')), 'reason': 'old candidates'})
        self.assertFalse(result.ok or result.stop)
        self.assertFalse(self.flags.completed_ids())

    async def test_multiple_answers_require_explicit_completion_after_publication(self):
        self.flags.multiple_answers = True
        result = await self.record()
        self.assertTrue(result.ok)
        self.assertFalse(result.stop)
        self.args['answer'] = 'second answer'
        with patch('spiritscout.blackboard.exchange.execute', return_value={'ok': False}):
            self.assertFalse((await self.record()).ok)
        self.assertEqual(len(self.flags.all()), 1)
        self.assertFalse(self.agent._tool_finish_challenge(self.task, {
            'answer_ids': list(self.flags.answer_ids('one')), 'reason': 'done'}).ok)
        self.assertTrue((await self.record()).ok)
        self.assertTrue(self.agent._tool_finish_challenge(self.task, {
            'answer_ids': list(self.flags.answer_ids('one')), 'reason': 'both confirmed'}).stop)

    async def test_missing_blackboard_or_invalid_refs_cannot_complete(self):
        with patch.object(self.agent.ctx, 'blackboard', None):
            self.assertFalse((await self.record()).ok)
        for refs in ('tool:x', [''], [12], []):
            self.args['evidence_refs'] = refs
            self.assertFalse((await self.record()).ok)
        self.assertFalse(self.flags.all())

    async def test_equal_answers_do_not_share_challenge_evidence(self):
        other = self.flags.register(self.args['answer'], challenge_id='other', found_by='fixture')
        self.assertTrue((await self.record()).ok)
        current = self.flags.get(self.args['answer'], challenge_id='one')
        self.assertNotEqual(current.flag_id, other.flag_id)
        self.assertEqual(current.evidence_refs, ['observed'])
        self.assertEqual(other.evidence_refs, [])
        self.assertEqual(self.flags.completed_ids(), {'one'})
        other_task = self.task.model_copy(deep=True)
        other_task.payload['challenge']['id'] = 'other'
        self.assertEqual(self.agent._shared_flags(other_task), [])

    async def test_failed_forged_and_cross_task_execution_cannot_complete(self):
        self.journal.begin('other', 'sandbox_exec', 'digest', 'never', scope=ExecutionScope(task_id='unrelated'))
        self.journal.transition('other', 'succeeded', result=ToolResult(tool='sandbox_exec', ok=True))
        self.journal.begin('failed', 'sandbox_exec', 'digest', 'never', scope=ExecutionScope(task_id='solve'))
        self.journal.transition('failed', 'failed', result=ToolResult(tool='sandbox_exec', ok=False, returncode=1))
        for ref in ('invented', 'other', 'failed'):
            self.args['evidence_refs'] = [ref]
            self.assertFalse((await self.record()).ok)
            self.assertFalse(self.flags.all())

    async def test_model_review_required_and_restored_for_finish(self):
        review = self.args.pop('review')
        self.assertFalse((await self.record()).ok)
        self.args['review'] = review
        self.flags.multiple_answers = True
        self.assertTrue((await self.record()).ok)
        self.args['answer'] = 'second'
        self.assertTrue((await self.record()).ok)
        restored = FlagManager(local_only=True, multiple_answers=True, store_path=self.root / 'flags.json')
        self.agent.flag_manager = restored
        stored = restored.all()[0].answer_review
        self.assertEqual({k: stored[k] for k in review}, review)
        self.assertEqual(stored['completion_assessment']['scope'], 'challenge')
        self.journal.transition('observed', 'failed', result=ToolResult(tool='sandbox_exec', ok=False))
        result = self.agent._tool_finish_challenge(self.task, {
            'answer_ids': sorted(restored.answer_ids('one')), 'reason': 'done'})
        self.assertFalse(result.ok)
        self.assertFalse(restored.completed_ids())

    async def test_blackboard_dependency_version_and_same_challenge_peer(self):
        self.bb.write(BlackboardLayer.TOPOLOGY, 'source', {'kind': 'finding', 'text': 'observed', 'evidence_refs': ['observed']})
        self.bb.write(BlackboardLayer.TOPOLOGY, 'derived', {'kind': 'finding', 'text': 'derived', 'evidence_refs': ['topology:source']})
        self.args['evidence_refs'] = ['topology:derived']
        self.bb.write(BlackboardLayer.TOPOLOGY, 'source', {'kind': 'finding', 'text': 'changed', 'evidence_refs': ['observed']})
        self.assertFalse((await self.record()).ok)
        self.journal.begin('peer-observed', 'sandbox_exec', 'digest', 'never', scope=ExecutionScope(task_id='peer'))
        self.journal.transition('peer-observed', 'succeeded', result=ToolResult(tool='sandbox_exec', ok=True))
        self.bb.write(BlackboardLayer.TASK_STATE, 'peer', {'task': self.task.model_copy(update={'task_id': 'peer'}).model_dump(mode='json')})
        self.args['evidence_refs'] = ['peer-observed']
        self.assertTrue((await self.record()).ok)
