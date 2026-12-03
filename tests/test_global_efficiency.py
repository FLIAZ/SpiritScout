"""长会话低水位整理、加密增量恢复、模型接力和请求尝试的离线验证。"""
from __future__ import annotations

import asyncio
import copy
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx

from spiritscout.agents.master.dag import TaskDAG
from spiritscout.blackboard import Blackboard
from spiritscout.core.exceptions import ConfigurationError
from spiritscout.core.models import AgentType, Task, TaskStatus
from spiritscout.ctf.platform import PlatformAdapter, parse_platform_profile
from spiritscout.gateway.attempts import (
    AttemptTrace,
    current_attempt_trace,
    tracked_request,
)
from spiritscout.gateway.context import (
    compact_history_tokens,
    decision_memory,
    decision_messages,
)
from spiritscout.tools.journal import ExecutionJournal
from tests import test_competition_continuous as continuous_fixture
from tests import test_steering_delivery as steering_fixture
from tests.test_platform_adapter import PROFILE, _challenge


class PersistenceEfficiencyTests(unittest.TestCase):
    def test_rolling_stage_advances_with_evidence_and_atomic_handoff(self):
        from spiritscout.ctf.execution_plan import (
            execute,
            gate,
            public_plan,
            read,
            view,
        )
        from spiritscout.tools.invocation import ExecutionScope
        from spiritscout.tools.spec import ToolResult

        def send(**args):
            return execute(self.bb, self.journal, args, task_id='rolling', route_id='r', actor='worker')
        first = [{'id':'observe','title':'读取中性样本','success_criteria':'取得样本原文','status':'running'},
                 {'id':'compare','title':'核对差异','success_criteria':'有对照结果','status':'pending'}]
        self.assertTrue(send(action='start',revision=0,stage={'id':'initial','goal':'确认处理边界','items':first})['ok'])
        self.assertEqual(gate(read(self.bb,'rolling','r'),'shell',{}),'','启用计划也不强制绑定每批实验')
        self.assertEqual(gate(read(self.bb,'rolling','r'),'shell',{'_plan_item':{'stage_id':'initial','item_id':'observe'}}),'')
        self.journal.begin('observed','fixture','one','safe',scope=ExecutionScope(task_id='rolling',route_id='r'))
        self.journal.transition('observed','succeeded',result=ToolResult(tool='fixture',ok=True,stdout='neutral'))
        self.assertTrue(send(action='advance',revision=1,changes=[
            {'id':'observe','status':'done','reason':'已读取原文','evidence_refs':['observed']},
            {'id':'compare','status':'running'}])['ok'])
        before = read(self.bb,'rolling','r')
        self.assertFalse(send(action='transition',revision=2,summary={'proven':[],'unknowns':[],'reason':'跳过','evidence_refs':[]},
            next_stage={'id':'second','goal':'后续验证','items':first})['ok'], '运行项不能被交接自动勾选')
        self.assertEqual(read(self.bb,'rolling','r'),before)
        summary={'proven':['样本原文已保存'],'unknowns':['新差异待解释'],'reason':'根据对照进入下一项验证','evidence_refs':['observed']}
        settled=copy.deepcopy(before['items'])
        settled[1].update(status='blocked',reason='需要下一阶段条件')
        next_stage={'id':'second','goal':'验证新发现的差异','items':[
            {'id':'observe','title':'构造新对照','success_criteria':'区分两种解释','status':'running'}]}
        self.assertFalse(send(action='transition',revision=2,items=settled,
            summary=summary,next_stage={**next_stage,'items':[]})['ok'])
        self.assertEqual(read(self.bb,'rolling','r'),before, '无效的新清单不会提前归档旧阶段')
        self.assertTrue(send(action='transition',revision=2,items=settled,summary=summary,next_stage=next_stage)['ok'])
        current=read(self.bb,'rolling','r')
        self.assertEqual(current['stage']['id'],'second')
        self.assertEqual(gate(current,'shell',{}),'')
        self.assertEqual(gate(current,'shell',{'_plan_item':{'stage_id':'second','item_id':'observe'}}),'')
        self.assertEqual(current['items'][0]['status'],'running', '跨阶段复用短 ID 不继承旧完成状态')
        self.assertEqual(current['history'][0]['stage']['status'],'blocked')
        self.assertEqual(current['history'][0]['items'][0]['status'],'done')
        self.assertNotIn('history',public_plan(current),'历史正文不随每次计划更新灌入模型')
        self.assertEqual(send(action='read',stage_id='initial')['stage']['summary'],summary)
        self.assertEqual(view(self.bb)['history'][0]['stage']['goal'],'确认处理边界')
        self.assertFalse(send(action='advance',revision=2,changes=[{'id':'observe','status':'running'}])['ok'])
        self.assertTrue(send(action='advance',revision=3,changes=[{'id':'observe','status':'blocked','reason':'尚缺少对照条件'}])['ok'])
        settled_stage=read(self.bb,'rolling','r')
        self.assertFalse(send(action='update',revision=4,items=[*settled_stage['items'],
            {'id':'another','title':'后续验证','success_criteria':'区分差异','status':'running'}])['ok'],
            '不能在已结算清单末尾无限追加新阶段工作')
        self.assertTrue(send(action='transition',revision=4,summary=summary)['ok'])
        closed=read(self.bb,'rolling','r')
        self.assertEqual(gate(closed,'shell',{}),'','阶段收口不禁止自主实验，状态更新在边界对账')
        next_stage['id']='third'
        self.assertTrue(send(action='transition',revision=5,summary=summary,next_stage=next_stage)['ok'])
        resumed=read(self.bb,'rolling','r')
        self.assertEqual(len(resumed['history']),2,'关闭后接续不会重复归档同一阶段')
        self.assertEqual(resumed['stage']['id'],'third')
        self.assertLess(len(json.dumps(public_plan(resumed))),len(json.dumps(resumed)))

    def test_executor_plan_is_explicit_versioned_and_preserves_items_and_owned_evidence(self):
        from spiritscout.ctf.execution_plan import execute, gate, read, view
        from spiritscout.tools.invocation import ExecutionScope
        from spiritscout.tools.spec import ToolResult

        def update(revision, items):
            return execute(self.bb, self.journal, {'action': 'update', 'revision': revision, 'items': items},
                           task_id='student', route_id='route', actor='worker')
        items = [{'id': 'model', 'title': '确认样本的处理边界', 'success_criteria': '有可复核的处理前后对照', 'status': 'running'},
                 {'id': 'verify', 'title': '验证最终结果', 'success_criteria': '独立重放一致', 'status': 'pending'}]
        self.assertEqual(gate({}, 'shell', {}),'','简单实验无需先列计划')
        self.assertTrue(update(0, items)['ok'])
        self.assertEqual(gate(read(self.bb, 'student', 'route'), 'shell', {}), '')
        self.assertFalse(update(0, items)['ok'], '拒绝旧版本覆盖')
        self.assertFalse(update(1, items[:1])['ok'], '不能靠删除未完成项制造完成')
        done = copy.deepcopy(items)
        done[0].update(status='done', reason='已核对对照记录', evidence_refs=['fake'])
        self.assertFalse(update(1, done)['ok'])
        for identifier, owner in [('other', 'someone'), ('own', 'student')]:
            self.journal.begin(identifier, 'fixture', identifier, 'safe', scope=ExecutionScope(task_id=owner, route_id='route'))
            self.journal.transition(identifier, 'succeeded', result=ToolResult(tool='fixture', ok=True))
        done[0]['evidence_refs'] = ['other']
        self.assertFalse(update(1, done)['ok'], '他人证据不能替自己完成')
        done[0]['evidence_refs'] = ['own']
        done[1]['status'] = 'running'
        self.assertTrue(update(1, done)['ok'])
        self.assertEqual(view(self.bb)['completed'], 1)
        self.assertTrue(gate(read(self.bb, 'student', 'route'), 'record_answer', {}))
        revised = copy.deepcopy(done)
        revised[0]['success_criteria'] = '新判据'
        self.assertFalse(update(2, revised)['ok'], '不能变更判据后保留原完成状态')
        done[1].update(status='withdrawn', reason='用户取消后续验证')
        self.assertTrue(update(2, done)['ok'])
        self.assertEqual(gate(read(self.bb, 'student', 'route'), 'finish_challenge', {}), '')
        self.assertEqual(view(self.bb)['total'], 1)
        restored = Blackboard(self.root/'session.db')
        try:
            self.assertEqual(read(restored, 'student', 'route')['items'], done)
            self.assertEqual(read(restored, 'student', 'other'), {})
        finally:
            restored.close()

    def test_ctf_and_competition_simple_work_is_unplanned_and_complex_work_opts_in(self):
        from spiritscout.core.models import RunMode
        from spiritscout.ctf.agents import CTFBaseAgent
        from spiritscout.ctf.contracts import _ToolOutcome
        for mode in (RunMode.CTF,RunMode.COMPETITION):
            agent=object.__new__(CTFBaseAgent)
            agent.ctx=SimpleNamespace(mode=mode,blackboard=self.bb,journal=self.journal,audit=Mock())
            agent.agent_id='worker'
            agent.agent_type=AgentType.CTF_WEB
            agent.tool_schemas=[{'type':'function','function':{'name':'shell','parameters':{'type':'object','properties':{}}}}]
            agent._tool_sandbox=AsyncMock(return_value=_ToolOutcome(ok=True,text='neutral'))
            task,route=SimpleNamespace(task_id=mode.value),SimpleNamespace(route_id='r')
            state={'adaptive_plan_contract_v1':True}
            async def call(name,args):
                return await agent._run_tool_call_inner(task,route,state,{'name':name,'arguments':args})
            for _ in range(8):
                self.assertTrue(asyncio.run(call('shell',{'command':'neutral'})).ok)
            self.assertNotIn('_plan_item',agent._model_tool_schemas()[0]['function']['parameters']['properties'])
            enabled=asyncio.run(call('update_plan',{'action':'start','revision':0,'stage':{'id':'complex','goal':'核对依赖条件'},
                'items':[{'id':'check','title':'验证条件','success_criteria':'有对照结果','status':'running'}]}))
            self.assertTrue(enabled.ok)
            self.assertTrue(state['plan_enabled'])
            self.assertTrue(asyncio.run(call('shell',{'command':'neutral'})).ok)
            self.assertEqual(agent._tool_sandbox.await_args.args[-1],{'command':'neutral'})
            blocked=asyncio.run(call('shell_wait',{'job_id':'job-one'}))
            self.assertFalse(blocked.ok)
            self.assertTrue(blocked.metadata['not_executed'])
            reviewed=asyncio.run(call('update_plan',{'action':'review','revision':1,'reason':'结果还在生成',
                'remaining_unknowns':['后台输出尚未到齐']}))
            self.assertTrue(reviewed.ok)
            self.assertNotIn('plan_pending_boundary',state)
            from spiritscout.ctf.execution_plan import boundary, read
            self.assertEqual(boundary(read(self.bb,task.task_id,'r'),state,'等待','job-one'),'')
            agent._is_lightweight=Mock(return_value=True)
            agent.challenge_id=lambda task:'neutral'
            route.name='solve'
            with patch('spiritscout.ctf.light_exploration.record_progress',return_value={'ok':True}):
                agent._record_public_progress(task,route,state,{'text':'检查条件','exploration':{'intent':'确认依赖'}})
                agent._record_public_progress(task,route,state,{'text':'需要验证新解释','exploration':{'intent':'验证新解释'}})
            calls_before=agent._tool_sandbox.await_count
            boundary_result=asyncio.run(call('shell',{'command':'neutral'}))
            self.assertFalse(boundary_result.ok,'启用计划后的显式研究问题变化才要求对账')
            self.assertEqual(agent._tool_sandbox.await_count,calls_before)
            rolled=asyncio.run(call('update_plan',{'action':'transition','revision':2,
                'items':[{'id':'check','title':'验证条件','success_criteria':'有对照结果','status':'blocked','reason':'须验证新解释'}],
                'summary':{'proven':[],'unknowns':['新解释是否成立'],'reason':'研究问题改变','evidence_refs':[]},
                'next_stage':{'id':'explain','goal':'区分新解释','items':[
                    {'id':'new-check','title':'检查新对照','success_criteria':'能够区分解释','status':'running'}]}}))
            self.assertTrue(rolled.ok)
            self.assertNotIn('plan_pending_boundary',state)
            self.assertTrue(asyncio.run(call('shell',{'command':'neutral'})).ok)
            self.assertEqual(read(self.bb,task.task_id,'r')['stage']['id'],'explain')
            self.assertFalse(hasattr(agent.ctx,'ring'),'简单执行、启用与边界对账均不依赖主控')

    def test_adaptive_guidance_replaces_old_policy_once_without_rewriting_history(self):
        from spiritscout.core.models import RunMode
        from spiritscout.ctf.agents import CTFBaseAgent
        from spiritscout.ctf.execution_plan import GUIDANCE

        for mode in (RunMode.CTF, RunMode.COMPETITION):
            agent = object.__new__(CTFBaseAgent)
            agent.ctx = SimpleNamespace(mode=mode)
            agent._is_lightweight = Mock(return_value=True)
            prefix = [{'role':'user','content':'existing conversation'}]
            state = {'messages':copy.deepcopy(prefix),'executor_plan_required':True,
                     'rolling_plan_contract_v1':True}
            agent._ensure_progress_guidance(state)
            once = copy.deepcopy(state['messages'])
            agent._ensure_progress_guidance(state)
            self.assertEqual(state['messages'],once)
            self.assertEqual(state['messages'][:len(prefix)],prefix)
            self.assertEqual(sum(row.get('content')==GUIDANCE for row in state['messages']),1)
            self.assertFalse(state['executor_plan_required'])
            self.assertFalse(state['rolling_plan_contract_v1'])
            self.assertTrue(state['adaptive_plan_contract_v1'])

    def test_adaptive_plan_wait_boundary_is_once_per_job_and_can_suspend_without_false_completion(self):
        from spiritscout.ctf.execution_plan import (
            acknowledge_boundary,
            boundary,
            execute,
            gate,
            read,
            view,
        )
        def send(**args):
            return execute(self.bb,self.journal,args,task_id='adaptive',route_id='r',actor='worker')
        self.assertTrue(send(action='start',revision=0,stage={'id':'wait','goal':'跟进依赖结果'},items=[
            {'id':'observe','title':'获取结果','success_criteria':'结果到齐','status':'running'}])['ok'])
        state={}
        self.assertTrue(boundary(read(self.bb,'adaptive','r'),state,'等待','job'))
        reviewed=send(action='review',revision=1,reason='等待结果到齐',remaining_unknowns=['输出尚未完成'])
        self.assertTrue(reviewed['ok'])
        acknowledge_boundary(state,'review',True,reviewed['plan'])
        for _ in range(10):
            self.assertEqual(boundary(read(self.bb,'adaptive','r'),state,'等待','job'),'','轮询同一后台任务不重复对账')
        self.assertTrue(boundary(read(self.bb,'adaptive','r'),state,'等待','another-job'))
        paused=send(action='suspend',revision=2,reason='当前只需等待，可自主跟进')
        self.assertTrue(paused['ok'])
        self.assertEqual(gate(read(self.bb,'adaptive','r'),'record_answer',{}),'')
        self.assertEqual(boundary(read(self.bb,'adaptive','r'),state,'等待','another-job'),'')
        self.assertEqual(view(self.bb)['items'],[])
        self.assertEqual(view(self.bb)['history'][0]['items'][0]['status'],'running','暂停不伪造完成')
        self.assertTrue(send(action='resume',revision=3,reason='出现新的依赖，需要计划')['ok'])
        self.assertEqual(view(self.bb)['total'],1)

    def test_optional_plan_batch_commits_first_but_bad_plan_does_not_block_ordinary_work(self):
        from spiritscout.ctf.contracts import _ToolOutcome
        from spiritscout.ctf.execution_plan import execute, gate, read
        from spiritscout.ctf.solver import SolverTurn

        for revision, expected_order in [(0, ['update_plan', 'shell']), (0, ['update_plan', 'shell'])]:
            order = []
            async def run(task, route, state, call):
                order.append(call['name'])
                if call['name'] == 'update_plan':
                    result = execute(self.bb, self.journal, call['arguments'], task_id='batch', route_id='r', actor='worker')
                    return _ToolOutcome(ok=result['ok'], text=json.dumps(result))
                self.assertEqual(gate(read(self.bb, 'batch', 'r'), 'shell', call['arguments']), '')
                return _ToolOutcome(ok=True, text='neutral result')
            agent = SimpleNamespace(ctx=SimpleNamespace(audit=Mock(),blackboard=self.bb), agent_id='worker',
                agent_type=AgentType.CTF_WEB, _run_tool_call=run, challenge_id=lambda task:'neutral',
                _observe_tool_result=Mock(), _finish_stage_handoff=lambda *args:None,
                _extend_or_finish=lambda plan,state,note:note, _save_inv_state=Mock(), _merge_note=lambda a,b:b)
            turn = SolverTurn(agent, SimpleNamespace(task_id='batch', payload={}), SimpleNamespace(route_id='r',name='solve'), None)
            turn.state = {'turn': 1, 'messages': []}
            calls = [{'id':'experiment','name':'shell','arguments':{}}, {'id':'plan','name':'update_plan', 'arguments':{
                'action':'update','revision':revision,'items':[{'id':'read','title':'读取中性样本',
                    'success_criteria':'取得原始文本','status':'running'}]}}]
            asyncio.run(turn._execute_calls(calls, False))
            self.assertEqual(order, expected_order)
            self.assertEqual([row['tool_call_id'] for row in turn.state['messages']], ['experiment','plan'])
            self.assertEqual(turn.state['messages'][0]['content'],'neutral result')
        phase=execute(self.bb,self.journal,{'action':'transition','revision':1,'items':[
            {'id':'read','title':'读取中性样本','success_criteria':'取得原始文本','status':'blocked','reason':'待验证新条件'}],
            'summary':{'proven':[],'unknowns':['新条件'],'reason':'进入验证阶段','evidence_refs':[]},
            'next_stage':{'id':'verify','goal':'验证差异','items':[
                {'id':'compare','title':'核对新对照','success_criteria':'区分解释','status':'running'}]}},
            task_id='batch',route_id='r',actor='worker')
        self.assertTrue(phase['ok'])
        prefix={'role':'user','content':'stable prefix'}
        turn.state={'turn':2,'messages':[copy.deepcopy(prefix)],'rolling_plan_contract_v1':True}
        asyncio.run(turn._execute_calls([{'id':'probe','name':'shell',
            'arguments':{'_plan_item':{'stage_id':'verify','item_id':'compare'}}}],False))
        self.assertEqual(turn.state['messages'][0],prefix)
        self.assertEqual(len(turn.state['messages']),2,'提醒复用现有结果消息，不增加模型轮次')
        self.assertEqual(turn.state['messages'][-1]['content'],'neutral result','普通批次不再追加计划提醒')
        self.assertEqual(agent.ctx.audit.log.call_args.args[2]['result'],'neutral result','原始输出和审计不混入提醒')
        # 只在真实等待恢复时提醒一次；轮询超时及重复读取同一完成结果不触发对账。
        metadata = {'wait_timed_out':True,'matched':False,'status':'running'}
        async def wait_result(*args):
            return _ToolOutcome(ok=metadata.get('status')!='failed',text='neutral wait result',metadata=metadata.copy())
        agent._run_tool_call=wait_result
        turn.state={'turn':3,'messages':[copy.deepcopy(prefix)],'plan_enabled':True}
        wait_call={'id':'wait','name':'shell_wait','arguments':{'job_id':'neutral-job'}}
        asyncio.run(turn._execute_calls([wait_call],False))
        self.assertNotIn('plan_pending_boundary',turn.state)
        self.assertEqual(turn.state['messages'][-1]['content'],'neutral wait result')

        metadata.update(status='failed',matched=False)
        asyncio.run(turn._execute_calls([wait_call],False))
        self.assertEqual(turn.state['plan_pending_boundary']['kind'],'等待结果恢复','后台失败也是需要处理的关键边界')
        metadata.update(wait_timed_out=False,matched=True,status='completed')
        asyncio.run(turn._execute_calls([wait_call],False))
        self.assertEqual(turn.state['plan_pending_boundary']['kind'],'等待结果恢复')
        self.assertIn('等待结果现已恢复',turn.state['messages'][-1]['content'])
        self.assertEqual(agent.ctx.audit.log.call_args.args[2]['result'],'neutral wait result')
        turn.state.pop('plan_pending_boundary')
        turn.state['plan_boundary_preapproved']=True
        asyncio.run(turn._execute_calls([wait_call],False))
        self.assertNotIn('plan_pending_boundary',turn.state)
        self.assertNotIn('plan_boundary_preapproved',turn.state,'边界核对只作用于当批，不能放行未来的其他边界')
        self.assertEqual(turn.state['messages'][-1]['content'],'neutral wait result')

    def test_explicit_goal_completion_waits_for_confirmation_without_blocking_submission(self):
        from spiritscout.ctf.execution_plan import confirm_goal, execute, gate, read

        args = {'action':'update','revision':0,'items':[
            {'id':'verify','title':'确认目标结果','success_criteria':'目标状态被确认',
             'status':'running','completion_event':'goal_confirmed'}]}
        self.assertTrue(execute(self.bb,self.journal,args,task_id='goal',route_id='r',actor='worker')['ok'])
        self.assertEqual(gate(read(self.bb,'goal','r'),'submit_flag',{}),'', '提交必须先于平台回执，不能形成死锁')
        self.assertEqual(read(self.bb,'goal','r')['items'][0]['status'],'running')
        confirm_goal(self.bb,'goal','r',receipt='已核对实际完成状态',actor='worker',challenge_id='neutral')
        after = read(self.bb,'goal','r')
        self.assertEqual(after['items'][0]['status'],'done')
        self.assertEqual(after['items'][0]['evidence_refs'],['goal:neutral'])
        confirm_goal(self.bb,'goal','r',receipt='重复回执',actor='worker',challenge_id='neutral')
        self.assertEqual(read(self.bb,'goal','r'),after)

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.bb = Blackboard(root / "session.db")
        self.root = root
        self.journal = ExecutionJournal(self.bb, root, "first")

    def tearDown(self) -> None:
        self.bb.close()
        self.tmp.cleanup()

    def test_incremental_chain_reopens_exactly_and_rebases_on_old_message_edit(self) -> None:
        state = {"messages": [], "turn": 0}
        for i in range(40):
            state["messages"].append({"role": "user", "content": f"record {i}:" + "x" * 3000})
            state["turn"] = i
            self.journal.checkpoint("ctf_conversation", "t:r", "turn_saved", state)
        with self.bb.transaction() as conn:
            rows = conn.execute("SELECT schema_version,length(state_cipher) FROM runtime_checkpoints").fetchall()
        # 新完整基线淘汰旧链，保留的增量仍必须可原样恢复。
        self.assertLessEqual(len(rows), 32)
        self.assertEqual(sum(row[0] == 1 for row in rows), 1)
        self.assertTrue(any(row[0] == 2 for row in rows))
        naive_bytes = sum(len(json.dumps({"messages": state["messages"][:i + 1]})) for i in range(40))
        self.assertLess(sum(row[1] for row in rows), naive_bytes / 3)
        reopened = ExecutionJournal(self.bb, self.root, "reopened")
        self.assertEqual(reopened.latest_checkpoint("ctf_conversation", "t:r")["state"], state)
        state["messages"][0]["content"] = "压缩后显式新基线"
        self.journal.checkpoint("ctf_conversation", "t:r", "turn_saved", state)
        restored = reopened.latest_checkpoint("ctf_conversation", "t:r")
        self.assertEqual(restored["schema_version"], 1)
        self.assertEqual(restored["state"], state)

    def test_missing_incremental_parent_does_not_silently_restore_wrong_history(self) -> None:
        base = self.journal.checkpoint("ctf_conversation", "t:r", "saved", {"messages": [{"role": "user", "content": "first"}]})
        self.journal.checkpoint("ctf_conversation", "t:r", "saved", {"messages": [
            {"role": "user", "content": "first"}, {"role": "assistant", "content": "second"}]})
        with self.bb.transaction() as conn:
            conn.execute("DELETE FROM runtime_checkpoints WHERE checkpoint_id=?", (base,))
        with self.assertRaises(ConfigurationError):
            self.journal.latest_checkpoint("ctf_conversation", "t:r")

    def test_decision_memory_survives_owner_recreation_and_keeps_current_authorization(self) -> None:
        owner = SimpleNamespace(ctx=SimpleNamespace(journal=self.journal))
        memory = decision_memory(owner, "plan")
        memory.prepare(decision_messages("契约", {"authorization": "仅测试 A"}))
        memory.commit('{"plan":[]}', reasoning="原始思考")
        original = copy.deepcopy(memory.messages)
        reopened = SimpleNamespace(ctx=SimpleNamespace(journal=ExecutionJournal(self.bb, self.root, "next")))
        restored = decision_memory(reopened, "plan")
        prepared = restored.prepare(decision_messages("契约", {"authorization": "仅测试 B，撤销 A"}))
        self.assertEqual(prepared[:len(original)], original)
        self.assertEqual(json.loads(prepared[-1]["content"])["patch"][0]["value"], "仅测试 B，撤销 A")
        restored.commit('{"plan":[]}')
        self.assertEqual(restored.snapshot["authorization"], "仅测试 B，撤销 A")

    def test_evicted_decision_is_restored_instead_of_cold_started(self) -> None:
        owner = SimpleNamespace(ctx=SimpleNamespace(journal=self.journal))
        for i in range(129):
            memory = decision_memory(owner, str(i))
            memory.prepare(decision_messages("契约", {"state": i}))
            memory.commit('{"plan":[]}')
        self.assertNotIn("0", owner._decision_memories)
        restored = decision_memory(owner, "0")
        self.assertEqual(restored.snapshot, {"state": 0})
        self.assertEqual(len(owner._decision_memories), 128)

    def test_handoff_is_explicit_and_rejects_other_challenge_instance_model_or_incomplete_pair(self) -> None:
        agent, _, task, route, _ = steering_fixture.SteeringExecutionTests()._solver()
        agent.ctx.journal = self.journal
        agent.ctx.blackboard = self.bb
        agent.ctx.gateway._model = "model-a"
        from spiritscout.ctf.execution_plan import execute, read, view

        original_plan = execute(self.bb,self.journal,{'action':'start','revision':0,
            'stage':{'id':'probe','goal':'确认依赖'},'items':[
                {'id':'check','title':'核对依赖','success_criteria':'取得对照结果','status':'running'}]},
            task_id=task.task_id,route_id=route.route_id,actor=agent.agent_id)['plan']
        source = {"messages": [{"role": "system", "content": "当前系统"},
                               {"role": "user", "content": "历史现场"},
                               {"role": "assistant", "content": "历史结论"}],
                  "concluded": True, "flags": ["old"]}
        agent._save_inv_state(task, route, source)
        continued = task.model_copy(deep=True, update={"task_id": "new-task"})
        continued.payload["continue_from"] = {"task_id": task.task_id, "route_id": route.route_id}
        def fresh() -> dict:
            return {"messages": [{"role": "system", "content": "当前系统"},
                                 {"role": "user", "content": "当前任务与授权"}],
                    "concluded": False, "flags": []}
        state = fresh()
        agent._inherit_conversation(continued, route, state)
        self.assertEqual(state["messages"][:3], source["messages"])
        self.assertEqual(state["messages"][-1]["content"], "当前任务与授权")
        self.assertFalse(state["concluded"])
        self.assertEqual(state["flags"], [])
        agent.ctx.gateway.chat.assert_not_awaited()
        self.assertEqual(view(self.bb)['total'],1,'接力后不能重复计入源计划')
        self.assertEqual([row['task_id'] for row in view(self.bb)['items']],['new-task'])
        self.assertEqual(read(self.bb,task.task_id,route.route_id)['items'],original_plan['items'],
                         '源计划保留原文，不能通过删除或伪造完成消除重复')
        agent._save_inv_state(continued,route,state)
        successor=continued.model_copy(deep=True,update={'task_id':'next-task'})
        successor.payload['continue_from']={'task_id':continued.task_id,'route_id':route.route_id}
        agent._inherit_conversation(successor,route,fresh())
        self.assertEqual([row['task_id'] for row in view(self.bb)['items']],['next-task'],'多次接力只显示分支末端')
        self.assertEqual(view(self.bb)['total'],1)
        self.assertTrue(execute(self.bb,self.journal,{'action':'suspend','revision':1,'reason':'接续自主探索'},
            task_id='next-task',route_id=route.route_id,actor=agent.agent_id)['ok'])
        self.assertEqual(view(self.bb)['total'],0,'暂停接力计划不会使旧计划重新成为当前工作')
        self.assertEqual(len(view(self.bb)['history']),1)
        self.assertTrue(execute(self.bb,self.journal,{'action':'start','revision':0,
            'stage':{'id':'probe','goal':'独立研究'},'items':[
                {'id':'check','title':'核对依赖','success_criteria':'取得结果','status':'running'}]},
            task_id='independent',route_id=route.route_id,actor=agent.agent_id)['ok'])
        self.assertEqual([row['task_id'] for row in view(self.bb)['items']],['independent'],
                         '不按标题或阶段名去重，独立任务必须保留')
        restored=Blackboard(self.root/'session.db')
        try:
            self.assertEqual(view(restored),view(self.bb),'重新打开数据库后仍按接力关系展示')
        finally:
            restored.close()
        for mutation in ("challenge", "instance", "model", "missing_selection"):
            changed = continued.model_copy(deep=True)
            if mutation == "challenge":
                changed.payload["challenge"]["id"] = "other"
            elif mutation == "instance":
                changed.payload["platform_handoff"] = {"instance_provisioning": {"start": "new"}}
            elif mutation == "model":
                agent.ctx.gateway._model = "model-b"
            else:
                changed.payload.pop("continue_from")
            rejected = fresh()
            agent._inherit_conversation(changed, route, rejected)
            self.assertEqual(len(rejected["messages"]), 2, mutation)
            agent.ctx.gateway._model = "model-a"
        source["response_models"] = ["unexpected-fallback"]
        agent._save_inv_state(task, route, source)
        rejected = fresh()
        agent._inherit_conversation(continued, route, rejected)
        self.assertEqual(len(rejected["messages"]), 2)
        source.pop("response_models")
        source["messages"].append({"role": "assistant", "tool_calls": [{"id": "unfinished"}]})
        agent._save_inv_state(task, route, source)
        rejected = fresh()
        agent._inherit_conversation(continued, route, rejected)
        self.assertEqual(len(rejected["messages"]), 2)

    def test_model_handoff_reference_survives_plan_insertion(self) -> None:
        dag = TaskDAG()
        result = dag.upsert_from_plan([{"tactic": "CTF-WEB", "title": "继续调查",
                                       "continue_from": {"task_id": "t", "route_id": "r"}}], 0)
        self.assertEqual(result.created[0].meta["continue_from"], {"task_id": "t", "route_id": "r"})

    def test_plan_revisions_are_atomic_versioned_and_keep_original_task_identity(self) -> None:
        from spiritscout.core.exceptions import SpiritScoutError

        dag = TaskDAG()
        node = dag.upsert_from_plan([{'tactic': 'ANALYZE', 'title': '核对样本',
            'success_criteria': '独立重放一致', 'unknowns_to_resolve': ['输出来源']}], 0).created[0]
        dag.attach_task(node.node_id, 'original-task')
        original = copy.deepcopy(dag.to_dict())
        for update in (
            {'node_id': node.node_id, 'revision': 99, 'reason': '过期修订'},
            {'node_id': node.node_id, 'revision': 0, 'reason': '错误依赖', 'depends_on': [node.node_id]},
        ):
            with self.assertRaises(SpiritScoutError):
                dag.upsert_from_plan([], 0, updates=[update])
            self.assertEqual(dag.to_dict(), original)
        result = dag.upsert_from_plan([], 0, updates=[{'node_id': node.node_id, 'revision': 0,
            'reason': '先区分来源再继续', 'remaining_unknowns': ['来源是否为缓存'], 'required_capabilities': ['可重放输入']}])
        self.assertEqual(result.updated, [node.node_id])
        self.assertIs(dag.get(node.node_id), node)
        self.assertEqual(node.task_ids, ['original-task'])
        self.assertEqual(node.meta['plan_revision'], 1)
        dag.mark(node.node_id, TaskStatus.FAILED)
        dag.upsert_from_plan([], 0, updates=[{'node_id': node.node_id, 'revision': 1,
            'reason': '样本已补齐，接续原任务', 'retry': True, 'continue_from': {'task_id': 'original-task', 'route_id': 'r'}}])
        self.assertEqual([item.node_id for item in dag.ready_nodes()], [node.node_id])
        self.assertEqual(len(dag.all_nodes()), 1)
        later = dag.upsert_from_plan([{'tactic': 'OTHER', 'title': '新的高价值未知', 'priority': 1}], 0).created[0]
        self.assertEqual(dag.ready_nodes()[0], later)
        dag.upsert_from_plan([], 0, updates=[{'node_id': node.node_id, 'revision': 2,
            'reason': '已有能力令该未知更接近目标', 'priority': 90}])
        self.assertEqual(dag.ready_nodes()[0], node)

    def test_evidence_changes_propagate_without_self_reporting_and_remain_until_reviewed(self) -> None:
        from spiritscout.agents.master.research_plan import refresh_evidence
        from spiritscout.core.models import BlackboardLayer

        self.bb.write(BlackboardLayer.ASSET, 'sample', {'value': 'version-one'})
        dag = TaskDAG()
        parent = dag.upsert_from_plan([{'tactic': 'SOURCE', 'title': '样本来源',
                                      'evidence_refs': ['asset:sample@1']}], 0).created[0]
        dag.mark(parent.node_id, TaskStatus.DONE)
        children = [dag.add_node(f'CHECK@{i}', '独立未知', depends_on=[parent.node_id]) for i in range(40)]
        for i in range(100):
            old = dag.add_node(f'HISTORY@{i}', '无关历史', meta={'investigation_contract': {'evidence_refs': ['asset:unused@1']}})
            dag.mark(old.node_id, TaskStatus.DONE)
        self.assertEqual(refresh_evidence(dag, self.bb), {})
        self.bb.write(BlackboardLayer.ASSET, 'sample', {'value': 'version-two'})
        with (patch.object(self.bb, 'read_versioned', wraps=self.bb.read_versioned) as read,
              patch.object(self.bb, 'record_versions', wraps=self.bb.record_versions) as versions):
            changed = refresh_evidence(dag, self.bb)
        self.assertEqual(read.call_count, 0, '版本检查不读取或解码证据正文')
        self.assertEqual(versions.call_count, 1, '共享依据批量读取，无关已完成计划不扫描')
        self.assertEqual(len(changed), 41)
        self.assertEqual(dag.ready_nodes(), [])
        self.assertEqual(refresh_evidence(dag, self.bb), changed, '无变化不重复产生新 token')
        dag.upsert_from_plan([], 0, updates=[{'node_id': parent.node_id, 'revision': 0,
            'reason': '已复核新样本，原结论仍有独立依据', 'review_token': changed[parent.node_id]['token']}])
        pending = refresh_evidence(dag, self.bb)
        self.assertNotIn(parent.node_id, pending)
        self.assertEqual(len(pending), 40, '上游确认不能替下游确认旧推导')
        dag.upsert_from_plan([], 0, updates=[{'node_id': child.node_id, 'revision': 0,
            'reason': '复核本分支前提', 'review_token': pending[child.node_id]['token']} for child in children])
        restored = TaskDAG.from_dict(dag.to_dict())
        self.assertEqual(refresh_evidence(restored, self.bb), {})
        self.bb.write(BlackboardLayer.ASSET, 'sample', {'value': 'version-three'})
        self.assertEqual(len(refresh_evidence(restored, self.bb)), 41, '再次变化必须重新复核，不永久豁免')

    def test_branch_overlap_uses_declared_unknown_experiment_conditions_and_basis(self) -> None:
        dag = TaskDAG()
        base = {'title': '区分样本来源', 'unknowns_to_resolve': ['来源'], 'next_minimal_experiment': '比较控制样本',
                'conditions': '样本 A', 'evidence_refs': ['sample-1']}
        first = dag.upsert_from_plan([{**base, 'tactic': 'FIRST'}], 0).created[0]
        duplicate = dag.upsert_from_plan([{**base, 'tactic': 'OTHER-ROLE', 'title': '换角色重复'}], 0)
        self.assertFalse(duplicate.created)
        self.assertEqual(duplicate.skipped[0]['existing_node_id'], first.node_id)
        for suffix, difference in enumerate(({'conditions': '样本 B'}, {'evidence_refs': ['sample-2']},
                                             {'next_minimal_experiment': '检查编码差异'},
                                             {'independent_verification': '独立工具验证前一分支输出'})):
            self.assertEqual(len(dag.upsert_from_plan([{**base, **difference, 'tactic': f'ALT@{suffix}'}], 0).created), 1)

    def test_changed_upstream_contract_requires_review_but_acknowledgment_does_not_repeat_it(self) -> None:
        from spiritscout.agents.master.research_plan import refresh_evidence

        dag = TaskDAG()
        first = dag.upsert_from_plan([{'tactic': 'SOURCE', 'title': '来源', 'conditions': '样本一'},
                                     {'tactic': 'FOLLOW', 'title': '后续验证', 'depends_on': ['SOURCE']}], 0)
        source, follow = first.created
        dag.mark(source.node_id, TaskStatus.RUNNING)
        self.assertEqual(refresh_evidence(dag, self.bb), {})
        dag.upsert_from_plan([], 0, updates=[{'node_id': source.node_id, 'revision': 0,
                                              'reason': '样本变化', 'conditions': '样本二'}])
        changed = refresh_evidence(dag, self.bb)
        self.assertIn(follow.node_id, changed)
        self.assertNotIn(source.node_id, changed, '在途目标修订本身不等于其结果无效')
        dag.upsert_from_plan([], 0, updates=[{'node_id': follow.node_id, 'revision': 0,
            'reason': '已核对新样本的依赖条件', 'review_token': changed[follow.node_id]['token']}])
        self.assertEqual(refresh_evidence(dag, self.bb), {})
        dag.upsert_from_plan([], 0, updates=[{'node_id': source.node_id, 'revision': 1,
                                              'reason': '仅完善显示标题', 'title': '来源已确认'}])
        self.assertEqual(refresh_evidence(dag, self.bb), {}, '标题和确认记录不触发下游复核')

    def test_completed_stage_new_criteria_requires_review_instead_of_claiming_goal_done(self) -> None:
        from spiritscout.agents.master.coordination import MasterCoordination
        from spiritscout.agents.master.research_plan import refresh_evidence, view

        dag = TaskDAG()
        node = dag.add_node('VERIFY', '核对结果')
        dag.mark(node.node_id, TaskStatus.DONE)
        dag.upsert_from_plan([], 0, updates=[{'node_id': node.node_id, 'revision': 0,
            'reason': '补充独立复现要求', 'success_criteria': '在独立样本中成立'}])
        review = refresh_evidence(dag, self.bb)
        self.assertEqual(view(MasterCoordination._dag_snapshot(dag))['items'][0]['status'], 'needs_review')
        dag.upsert_from_plan([], 0, updates=[{'node_id': node.node_id, 'revision': 1,
            'reason': '接续验证新判据', 'retry': True, 'review_token': review[node.node_id]['token']}])
        self.assertEqual(dag.ready_nodes(), [node])
        obsolete = dag.upsert_from_plan([{'tactic': 'OBSOLETE', 'title': '已无价值的分支',
                                        'evidence_refs': ['asset:missing@1']}], 0).created[0]
        self.assertIn(obsolete.node_id, refresh_evidence(dag, self.bb))
        dag.mark(obsolete.node_id, TaskStatus.FAILED)
        dag.upsert_from_plan([], 0, updates=[{'node_id': obsolete.node_id, 'revision': 0,
                                            'reason': '明确撤回，无需继续研究', 'withdraw': True}])
        self.assertEqual(refresh_evidence(dag, self.bb), {}, '无在途依赖的撤回分支不继续消耗监控和督导')
        index = view(MasterCoordination._dag_snapshot(dag))
        self.assertEqual(next(row for row in index['items'] if row['id'] == obsolete.node_id)['status'], 'withdrawn')

    def test_plan_tracks_public_execution_without_extra_model_reporting_or_false_completion(self) -> None:
        from spiritscout.agents.master.research_plan import view

        nodes = [{'node_id': 'primary', 'status': 'running', 'task_ids': ['handoff', 'worker']},
                 {'node_id': 'separate', 'status': 'pending', 'task_ids': ['other']}]
        stages = {'items': [{'id': 'first', 'task_id': 'worker', 'body': '已核对输入', 'status': 'done'},
                            {'id': 'internal', 'task_id': 'worker', 'body': '', 'status': 'done'},
                            {'id': 'second', 'task_id': 'handoff', 'body': '正在比对差异', 'status': 'running'},
                            {'id': 'unrelated', 'task_id': 'other', 'body': '独立核对', 'status': 'done'}]}
        original = copy.deepcopy((nodes, stages))
        plan = view(nodes, stages)
        self.assertEqual(plan['items'][0], {'id': 'primary', 'status': 'running', 'activity_ids': ['first', 'second']})
        self.assertEqual(plan['items'][1]['activity_ids'], ['unrelated'])
        self.assertEqual(plan['completed'], 0, '执行进展完成不等于目标完成，也不捏造 DAG 阶段')
        self.assertEqual(plan['total'], 2)
        self.assertEqual((nodes, stages), original, '展示投影不反向改动规划或模型上下文')
        self.assertNotIn('activity_ids', view(nodes)['items'][0], '没有公开进展的旧记录保持兼容')

    def test_metadata_versions_batch_missing_records_and_more_than_sql_parameter_page(self) -> None:
        from spiritscout.core.models import BlackboardLayer

        for i in range(405):
            self.bb.write(BlackboardLayer.ASSET, f'sample-{i}', {'value': i})
        refs = [(BlackboardLayer.ASSET, f'sample-{i}') for i in range(406)]
        refs += [(BlackboardLayer.TOPOLOGY, 'absent'), refs[0]]
        versions = self.bb.record_versions(refs)
        self.assertEqual(len(versions), 407)
        self.assertEqual(versions[refs[0]], 1)
        self.assertIsNone(versions[(BlackboardLayer.ASSET, 'sample-405')])
        self.assertIsNone(versions[(BlackboardLayer.TOPOLOGY, 'absent')])
        self.assertEqual(self.bb.record_versions([]), {})

    def test_work_metrics_use_metadata_and_do_not_call_repeated_requests_redundant_experiments(self):
        from spiritscout.tools.invocation import ExecutionScope
        from spiritscout.tools.spec import ToolResult

        for key, name in (('one', 'fixture'), ('two', 'fixture'), ('wait', 'task_wait')):
            self.journal.begin(key, name, 'same', 'safe', scope=ExecutionScope(task_id='neutral'))
            self.journal.transition(key, 'succeeded', result=ToolResult(tool=name, ok=True))
        with patch.object(self.journal, 'result', side_effect=AssertionError('指标不可解密正文')):
            report = self.journal.work_metrics()
        self.assertEqual(report['completed_requests'], 3)
        self.assertAlmostEqual(report['identical_request_ratio'], 1 / 3)
        self.assertNotIn('redundant_experiment_ratio', report)
        self.assertGreaterEqual(report['background_wait_seconds_sum'], 0)

    def test_task_feedback_is_not_evicted_by_other_jobs_and_unchanged_results_are_not_decrypted(self) -> None:
        from spiritscout.agents.master.evidence import execution_digest
        from spiritscout.tools.invocation import ExecutionScope
        from spiritscout.tools.spec import ToolResult

        self.journal.begin('slow-result', 'fixture', 'sample', 'safe', scope=ExecutionScope(task_id='slow'))
        self.journal.transition('slow-result', 'succeeded', result=ToolResult(tool='fixture', ok=True, stdout='完整依据'))
        for i in range(510):
            self.journal.begin(f'other-{i}', 'fixture', str(i), 'safe', scope=ExecutionScope(task_id='busy'))
        cache = {}
        with patch.object(self.journal, 'result', wraps=self.journal.result) as decrypt:
            first = execution_digest(self.journal, 'slow', cache)
            self.assertEqual(decrypt.call_count, 1)
            for _ in range(20):
                self.assertEqual(execution_digest(self.journal, 'slow', cache), first)
            self.assertEqual(decrypt.call_count, 1, '普通轮询不重复解密和哈希未变化的结果')
        self.assertEqual(first[0]['stdout_preview'], '完整依据')
        first[0]['stdout_preview'] = 'caller mutation'
        self.assertEqual(execution_digest(self.journal, 'slow', cache)[0]['stdout_preview'], '完整依据')
        self.journal.transition('slow-result', 'succeeded', result=ToolResult(tool='fixture', ok=True, stdout='修订后的依据'))
        self.assertEqual(execution_digest(self.journal, 'slow', cache)[0]['stdout_preview'], '修订后的依据')

    def test_low_watermark_prevents_every_turn_compaction(self) -> None:
        messages = [{"role": "system", "content": "角色"}, {"role": "user", "content": "授权"}]
        for i in range(50):
            messages.extend([{"role": "assistant", "content": "判断"},
                             {"role": "tool", "content": "x" * 3000}])
        compact_history_tokens(messages, 30000)
        rewritten = 0
        for i in range(20):
            messages.extend([{"role": "assistant", "content": "新判断"},
                             {"role": "tool", "content": "y" * 3000}])
            rewritten += compact_history_tokens(messages, 30000)
        self.assertLessEqual(rewritten, 2)


class RequestAndSchedulingTests(unittest.IsolatedAsyncioTestCase):
    async def test_request_retries_keep_separate_unknown_and_reported_usage(self) -> None:
        audit = Mock()
        trace = AttemptTrace(audit, "agent", {"call_id": "call", "model": "fixture"})
        token = current_attempt_trace.set(trace)
        try:
            with self.assertRaises(ValueError):
                await tracked_request(AsyncMock(side_effect=ValueError("unsupported")))
            await tracked_request(AsyncMock(return_value=SimpleNamespace(usage={
                "prompt_tokens": 100, "completion_tokens": 10, "prompt_cache_hit_tokens": 90})))
        finally:
            current_attempt_trace.reset(token)
        rows = [call.args[2] for call in audit.log.call_args_list if call.args[0] == "model.attempt_finished"]
        self.assertEqual([row["status"] for row in rows], ["failed", "completed"])
        self.assertEqual(rows[0]["usage_status"], "unknown")
        self.assertNotIn("input_tokens", rows[0])
        self.assertEqual(rows[1]["cached_input_tokens"], 90)
        self.assertNotEqual(rows[0]["attempt_id"], rows[1]["attempt_id"])

    async def test_cancelled_stream_keeps_usage_already_reported(self) -> None:
        audit = Mock()
        trace = AttemptTrace(audit, "agent", {"call_id": "call"})
        trace.start(streaming=True)
        trace.usage({"prompt_tokens": 200, "completion_tokens": 8})
        trace.finish("cancelled")
        row = audit.log.call_args.args[2]
        self.assertEqual(row["status"], "cancelled")
        self.assertEqual(row["usage_status"], "reported")
        self.assertEqual(row["input_tokens"], 200)
        trace.finish("failed")
        self.assertEqual(audit.log.call_count, 2)

    async def test_unchanged_valid_refill_is_not_repeated_but_new_facts_wake_planner(self) -> None:
        adapter = PlatformAdapter(parse_platform_profile(PROFILE), continuous=True)
        adapter._client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(
            200, json={"data": {"challenges": [_challenge("c1"), _challenge("c2")]}}
            if request.url.path.endswith("/challenges") else {"container_addr": "http://fixture.box"})))
        self.addAsyncCleanup(adapter.aclose)
        await adapter.list_challenges()
        await adapter.ensure_instance({"id": "c1"})
        hold = asyncio.Event()
        async def run(task: Task) -> None:
            await hold.wait()
        master = continuous_fixture.ContinuousCompetitionTests()._master(adapter, run, planning=True)
        master.ctx.extra["competition_context"] = {"challenges": [{"id": "c1"}, {"id": "c2"}]}
        master._llm_plan = AsyncMock(return_value={"dag_nodes": [], "analysis": "等待新证据"})
        world = {"revision": 1}
        master._world_state = lambda: dict(world)
        dag = TaskDAG()
        node = dag.add_node("CTF-WEB", "c1", meta={"challenge": {"id": "c1"}})
        dag.mark(node.node_id, TaskStatus.RUNNING)
        task = Task(task_id="c1", task_type="ctf_solve", target="http://fixture.box",
                    agent_type=AgentType.CTF_WEB, payload={"challenge": {"id": "c1"}})
        job = asyncio.create_task(master._dispatch({"dag": dag.to_dict(), "round_no": 0,
            "target": "http://fixture.box", "tasks_dispatched": [{"node_id": node.node_id,
                                                                     "task": task.model_dump(mode="json")}]}))
        try:
            await asyncio.sleep(0.08)
            self.assertEqual(master._llm_plan.await_count, 1)
            world["revision"] = 2
            await asyncio.sleep(0.08)
            self.assertEqual(master._llm_plan.await_count, 2)
            master._llm_plan.return_value = {"dag_nodes": [], "recheck_after_seconds": 0.02}
            world["revision"] = 3
            await asyncio.sleep(0.08)
            self.assertGreaterEqual(master._llm_plan.await_count, 4)
        finally:
            hold.set()
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)


if __name__ == "__main__":
    unittest.main()


class SharedMutationTests(unittest.IsolatedAsyncioTestCase):
    async def test_shared_environment_serializes_declared_writes_until_cleanup_finishes(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from spiritscout.tools.registry import ToolRegistry
        from spiritscout.tools.spec import ToolKind, ToolResult, ToolSpec

        registry = ToolRegistry(SimpleNamespace())
        registry._authorize = AsyncMock(return_value=None)
        started, cleanup_started, cleanup_done, second_started = (asyncio.Event() for _ in range(4))

        async def mutate(action, label, **kwargs):
            if label == 'first':
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cleanup_started.set()
                    await cleanup_done.wait()
            else:
                second_started.set()
            return ToolResult('fixture-mutate', ok=True)

        registry.register_builtin('fixture-mutate', mutate, ToolSpec(name='fixture-mutate', kind=ToolKind.BUILTIN,
            allowed_params={'action', 'label'}))
        args = {'action': 'intrusive_write'}
        first = asyncio.create_task(registry.call('fixture-mutate', {**args, 'label': 'first'}, _environment_id='shared-instance'))
        await started.wait()
        second = asyncio.create_task(registry.call('fixture-mutate', {**args, 'label': 'second'}, _environment_id='shared-instance'))
        first.cancel()
        await cleanup_started.wait()
        await asyncio.sleep(0)
        self.assertFalse(second_started.is_set(), '取消等待不能提前释放现场写所有权')
        cleanup_done.set()
        await asyncio.gather(first, return_exceptions=True)
        await second
        self.assertTrue(second_started.is_set())
