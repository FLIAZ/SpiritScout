"""CTF 与智能体的持续调查：在途研究不分批收尾，按实际变化调整分工。"""
from __future__ import annotations

import asyncio
import copy
import json
import math
import time
from typing import Any

from spiritscout.agents.master.contracts import TACTIC_AGENT_MAP
from spiritscout.agents.master.dag import TaskDAG
from spiritscout.agents.master.evidence import (
    InvestigationFeedback,
    SupervisionGate,
    feedback_revisions,
    research_context,
)
from spiritscout.blackboard.research import GUIDANCE as RESEARCH_GUIDANCE
from spiritscout.core.exceptions import SpiritScoutError
from spiritscout.core.models import (
    AgentType,
    BlackboardLayer,
    RunMode,
    Task,
    TaskStatus,
)
from spiritscout.gateway import chat_decision
from spiritscout.gateway.backends import extract_json
from spiritscout.gateway.context import decision_memory, decision_messages


class MasterInvestigation:
    _INVESTIGATION_INTERVAL = 1.0
    _EXECUTION_FEEDBACK_INTERVAL = 30.0  # 合并工具结果的节流，不限制调查时长或次数。

    async def _llm_investigation(self, state: dict, progress: dict, events: list[str],
                                 feed: list[dict]) -> dict[str, Any]:
        # 保留原汇总阶段的复核交接，但只等待本次决策协程，主调度仍可接收用户变化。
        if not feed and not progress.get('tasks') and (drain := self.ctx.extra.get('verification_drain')):
            await drain()
        dag = TaskDAG.from_dict(state['dag'])
        requested = {item['id']: item for task in progress['tasks'] for item in task.get('assistance_requests', [])}
        instruction_feedback = {instruction['id']: {
            'task_id': task['task_id'], 'instruction': instruction.get('hint', ''),
            'feedback': {route: feedback for route, feedback in (instruction.get('feedback') or {}).items()
                         if feedback.get('status') != 'delivered' and feedback.get('detail')}}
            for task in progress['tasks'] for instruction in task.get('steering', [])
            if any(row.get('status') != 'delivered' and row.get('detail')
                   for row in (instruction.get('feedback') or {}).values())}
        progress = {**progress, **{key: [{name: value for name, value in task.items()
                                        if name not in {'_supervision', 'assistance_requests'}}
                                       for task in progress.get(key, [])] for key in ('tasks', 'completed_tasks')}}
        for task in progress['tasks']:
            owner = next((node for node in dag.all_nodes() if task['task_id'] in node.task_ids), None)
            if owner and task.get('investigation_contract') == owner.meta.get('investigation_contract'):
                task.pop('investigation_contract', None)  # 同一契约集中在计划中，按 task_ids 关联。
            # 正文集中在受保护的 instruction_feedback，进度只留投递状态，避免重复输入。
            task['steering'] = [{**instruction, 'feedback': {
                route: {name: value for name, value in feedback.items() if name != 'detail'}
                for route, feedback in (instruction.get('feedback') or {}).items()}}
                for instruction in task.get('steering', [])]
        research = self.ctx.ring.research_updates_for([
            row['task_id'] for row in [*progress['tasks'], *progress.get('completed_tasks', [])]]) if self.ctx.ring else {}
        # 沿用已有的上下文优化开关；真实模型对照通过前不改变默认请求契约。
        if getattr(getattr(self.ctx.gateway, 'config', None), 'compact_decision_patches', False):
            research = research_context(research)
        from spiritscout.blackboard.research import critical_claims

        claims = critical_claims(self.ctx.blackboard, [row['task_id']
            for row in [*progress['tasks'], *progress.get('completed_tasks', [])]])
        visible_nodes = {node.node_id for node in self._decision_nodes(dag)}
        payload = {
            'mission': self._mission(), 'events': events,
            'instruction_feedback': instruction_feedback,
            'research_updates': research,
            **({'critical_claims': claims} if claims else {}),
            'competition_context': self._competition_context(),
            'competition_status': self._competition_status(dag),
            'world_state': self._world_state(), 'progress': progress,
            'guidance_requests': list(requested.values()),
            'scanner': self._scanner_context(),
            'available_tactics': {key: {'agent': agent.value, 'task_type': kind}
                                 for key, (agent, kind) in (self.ctx.tactic_map or TACTIC_AGENT_MAP).items()},
            'existing_nodes': [{key: value for key, value in row.items() if key in
                               ('node_id', 'tactic', 'title', 'status', 'depends_on', 'task_ids',
                                'investigation_contract', 'plan_revision', 'plan_priority', 'plan_reason', 'evidence_review', 'evidence_ack')
                               and (value or key in {'node_id', 'tactic', 'title', 'status', 'depends_on', 'task_ids', 'plan_priority'})}
                              for row in self._dag_snapshot(dag) if row['node_id'] in visible_nodes],
            **({'plan_history': {'total': len(dag.all_nodes()), 'inline': len(visible_nodes),
                'blackboard_ref': {'layer': 'task_state', 'record_id': 'dag-snapshot'},
                'notice': '当前阶段、待复核节点、最近方向与所依赖的祖先完整保留；其他历史未被删除，可用 blackboard_read 按需分页读取。'}}
               if len(visible_nodes) < len(dag.all_nodes()) else {}),
            'conversation_refs': self._conversation_refs(dag),
            'execution_recovery': self.ctx.extra.get('execution_recovery', {}),
            'solved_challenge_ids': self._flag_solved_ids(),
            'last_plan_result': {key: value for key, value in self.ctx.extra.get('last_plan_result', {}).items()
                                 if key != 'round'},
            'new_messages': feed,
            'chat_history': (self.ctx.extra.get('dialogue_history') or [])[-12:],
            'constraints': (
                '这是持续调查。按目标、证据、未知与新假设更新研究，不按轮次收尾。'
                '你是按需辅导的老师，执行者自主探索整个问题。仅在求助、机器发现明显阻塞或停滞、跨方向协调、用户要求时介入；'
                '给有区分度的提示、前提或反例，不给照做清单、不重复当前工作。保留在途对话和实验，不把正常探索拆成逐项请示。'
                'research_model_changed 只代表模型或依据变化；检查跨分支能力能否组合、前提是否失效或反证是否越界，正常探索无需发指导。'
                'research_updates 按稳定ID自动同步公开说明，仍属未验证声明；先核对新观察及 instruction_feedback 纠正，有反证则撤回旧前提。'
                'execution_feedback 是运行时观测，不是学生主动求助；没有 guidance_requests 不声称其求助。'
                '已有反馈未出现新的具体阻塞时保持等待，提示只覆盖一个关键缺口，不替执行者安排完整步骤。'
                '对照须区分解释；身份不匹配、基线失败、观测陈旧/不完整、通道未校准或阳性对照未命中均属测量未定，不能排除假设。'
                '提示可附 evidence_refs:[实际版本引用]，核对 critical_claims 的测试范围和相反观察；提示说明依据、未验证前提及结果的解释边界。重做须说明新条件或原实验失效；未知机制不称唯一/必然。'
                '允许无新证据时提出不同假设或方法；新增分支说明未知、区别及验证方式，避免仅换角色/标题。'
                '计划就是 existing_nodes，按 task_ids 关联执行者契约；从目标缺口与已有能力选择能区分解释的最小实验，按目标关联、信息价值和成本排序。'
                'dag_nodes 可附 priority:0–100、success_criteria、conditions、required_capabilities:[str]、capability_refs:[已有版本引用]；'
                'unknowns_to_resolve 表达分工，确需同实验独立复核时附 independent_verification:理由。'
                '用 plan_updates:[{node_id,revision:当前plan_revision（缺省0）,reason,可修订title、priority或上述契约字段,'
                'remaining_unknowns:[str],evidence_refs:[str],depends_on:[现有节点ID]（仅待执行节点）,withdraw:true（仅待执行或失败节点）,'
                'retry:true（仅失败或撤回节点）,continue_from:{task_id,route_id}（复用对话时）}] 修订原计划。'
                'evidence_review 是引用变化而非技术反证；复核原文及依赖后，可在修订中附 review_token:当前token 和理由确认，'
                '或调整依据与后续实验；不要无依据沿用受影响的能力。阶段完成不等于目标达成。'
                '接力不必等其他分支结束；续接研究从 conversation_refs 选择 continue_from，独立验证可省略。'
                '历史工具不重放；当前授权和用户答复优先。'
                '返回 JSON：{action:"continue"|"wait"|"finish",reason:str,reply:str,'
                'dag_nodes:[{tactic:str,title:str,challenge_id:str,target:str（可选）,'
                'depends_on:[依赖战术名],expected_information:str,decision_impact:str,'
                'next_minimal_experiment:str,unknowns_to_resolve:[str],'
                'continue_from:{task_id:str,route_id:str}（可选）,'
                'max_routes:正整数（可选，确需同角色独立并行假设时）,'
                'reasoning_effort:"low"|"medium"|"high"|"xhigh"|"max"（可选）}],'
                'steering:[{agent:str,task_id:str,hint:str,rationale:str,supersedes:[旧指令ID]}],'
                'guidance_answers:[{request_id:str,hint:str}],hints:[{task_id:str,hint:str,rationale:str}],'
                'handoff_tasks:[{task_id:str,status:"completed"|"partial"|"blocked",reason:str,'
                'evidence_refs:[本任务执行ID],resolved_unknowns:[str],remaining_unknowns:[str]}],'
                'retry_challenges:[{id:str,reason:str}],retain_instances:[题号],'
                'defer_challenges:[{id:str,reason:str,cancel_running:bool,release_instance:bool}],'
                'questions:[{question:str,options:[str],blocking_task_ids:[str]}],'
                'scan_control:扫描控制指令（可选，按 scanner 中的契约）,'
                'recheck_after_seconds:正数（仅明确需要定时复查时）,request_advice:bool（可选，需要独立建议时）}。'
                'tactic 仅选 available_tactics，同方向新分支用 tactic@唯一序号，序号不表示轮次。'
                'challenge_id 引用原始清单，不复写题目对象；依赖只表达真实前置条件。'
                'CLI、浏览器、HTTP均可接入平台，无须HTTP档案；平台入口不等于赛题现场。题库未导入时按用户原话接入，'
                '实测列题导入 competition_catalog；执行者不重复登录、启动评测或下载全库。按需读目录与题号完整材料，'
                '完整性只看 catalog.complete/expected_total，不把采样当全量。'
                '按原契约重试/保留/暂缓，不按平台名套流程。暂缓只停新派工；cancel_running=true取消在途，release_instance=true释放现场。'
                '依据进展、重建成本和下项验证价值保留/释放。'
                'guidance_requests 逐项用 guidance_answers 按 request_id 回答。参考提示用 hints，无需回执；'
                'steering 仅投 progress.tasks 内在途任务，用于用户要求或必须协调的动作，以实际回执为准。'
                '未收口指令不重发；替代旧指导须显式 supersedes，核对脚本内部重试和在途进程。'
                'execution_feedback 来自实际执行，无需自报；退出码/HTTP状态/签名不是收益。重复结果应指出下一实验新增信息。'
                'investigation_contract 只约定目标/未知；有接力价值才用 handoff_tasks 在工具边界保存对话，不依赖执行者自报。'
                'completed 须引用本任务成功执行，partial/blocked 列剩余未知；阶段完成不等于整题完成，接续不重放工具。'
                '有用户消息则 reply 简洁作答，否则可空；不讲轮次、不复述全历史、不把排队说成执行。CTF可问用户独有信息，无需操作审批。'
                'wait 必须有在途结果、答复或现场变化等来源，无变化不重调；否则选择新实验、澄清或如实结束。'
                'finish 说明目标完成或不能继续的原因，耗时、任务数、暂未得分不是结束条件。仅明确需要定时复查时给 recheck_after_seconds。'
                + ('智能体模式无人值守，不向用户提问；缺少条件时推进不依赖该条件的研究，并如实标明阻塞。'
                   if getattr(self.ctx.policy, 'mode', None) == RunMode.COMPETITION else '')),
        }
        response = await chat_decision(
            self.ctx.gateway, decision_messages(self._system_prompt() + '\nROLE: investigation\n' + RESEARCH_GUIDANCE, payload, 16000),
            memory=decision_memory(self, 'investigation'), audit=self.ctx.audit, actor=self.agent_id,
            task_type='meta_planning', response_format='json',
            reasoning_effort='low' if feed or not dag.all_nodes() else self._master_effort)
        data = extract_json(response.content)
        if isinstance(data, dict):
            data = await self._consult_secretary(data, {'phase': 'investigation', 'events': events,
                                                       'target': state['target'], 'mission': self._mission()})
        if (not isinstance(data, dict) or data.get('action') not in {'continue', 'wait', 'finish'}
                or not isinstance(data.get('reason'), str) or not data['reason'].strip()
                or not isinstance(data.get('dag_nodes', []), list)
                or not isinstance(data.get('plan_updates', []), list)
                or not isinstance(data.get('steering', []), list)
                or not isinstance(data.get('handoff_tasks', []), list)
                or not isinstance(data.get('guidance_answers', []), list) or not isinstance(data.get('hints', []), list)
                or (getattr(self.ctx.policy, 'mode', None) == RunMode.COMPETITION and data.get('questions'))
                or (feed and (not isinstance(data.get('reply'), str) or not data['reply'].strip()))):
            raise SpiritScoutError('持续调查未返回有效的调整、等待或结束决策')
        answered = {item['request_id'] for item in data.get('guidance_answers', [])
                    if isinstance(item, dict) and isinstance(item.get('request_id'), str)}
        handed_off = {item['task_id'] for item in data.get('handoff_tasks', [])
                      if isinstance(item, dict) and isinstance(item.get('task_id'), str)}
        if data['action'] != 'finish' and any(identifier not in answered and item['task_id'] not in handed_off
                                             for identifier, item in requested.items()):
            raise SpiritScoutError('主控未答复待处理的具体求助')
        return data

    def _mentor_outputs(self, decision: dict, active: list[dict], requests: list[dict]) -> tuple[list, list]:
        if any(not isinstance(decision.get(key, []), list) for key in ('guidance_answers', 'hints')):
            raise SpiritScoutError('主控提示与求助答复须为列表')
        task_ids = {task['task_id'] for task in active}
        allowed = {request['id'] for request in requests}
        answers, hints = [], []
        def check_basis(item: dict) -> None:
            refs = item.get('evidence_refs', [])
            if not isinstance(refs, list):
                raise SpiritScoutError('提示依据须为版本引用列表')
            from spiritscout.blackboard.provenance import resolve_source

            bb = self.ctx.blackboard
            for ref in refs:
                if not isinstance(ref, str):
                    raise SpiritScoutError('提示依据引用无效')
                with bb.transaction() as conn:
                    source = resolve_source(conn, ref)
                if not source.get('resolved'):
                    raise SpiritScoutError('提示依据已失效，须依据当前现场重新判断')
                if source.get('kind') == 'blackboard':
                    if not ref.rpartition('@')[2].isdigit():
                        raise SpiritScoutError('提示中的黑板依据须明确版本，不能自动提升历史引用')
                    current = bb.read_versioned(BlackboardLayer(source['layer']), source['record_id'])
                    if not current or current[1] != source.get('version'):
                        raise SpiritScoutError('生成提示期间依据版本变化，旧提示未应用')

        for item in decision.get('guidance_answers', []):
            if (not isinstance(item, dict) or not isinstance(item.get('request_id'), str) or item['request_id'] not in allowed
                    or not isinstance(item.get('hint'), str) or not item['hint'].strip()):
                raise SpiritScoutError('主控求助答复缺少有效问题引用或提示')
            check_basis(item)
            answers.append((item['request_id'], item['hint']))
        for item in decision.get('hints', []):
            if (not isinstance(item, dict) or not isinstance(item.get('task_id'), str) or item['task_id'] not in task_ids
                    or not isinstance(item.get('hint'), str) or not item['hint'].strip()):
                self.ctx.audit.log('decision.change', self.agent_id, {
                    'action': 'guidance_deferred', 'reason': '参考提示收件任务已结束或内容无效，未投递；保留其他有效决策。'})
                continue
            check_basis(item)
            hints.append((item['task_id'], item['hint'], str(item.get('rationale') or '')))
        return answers, hints

    def _accept_investigation_feed(self, feed: list[dict], reply: str) -> None:
        if not feed or not reply:
            return
        history = self.ctx.extra.get('dialogue_history')
        if isinstance(history, list):
            history.append({'role': 'assistant', 'content': reply})
        self.ctx.audit.log('master.reply', self.agent_id, {'text': reply})
        callback = self.ctx.extra.get('on_user_feed')
        if callback is not None:
            callback(feed)
        else:
            inbox = self.ctx.extra.get('user_inbox', [])
            inbox[:] = [item for item in inbox if item not in feed]

    def _stage_handoffs(self, items: list, running: dict) -> list[tuple[str, dict]]:
        """校验主控选择的对象与证据归属，不替模型判断阶段是否完成。"""
        if not isinstance(items, list):
            raise SpiritScoutError('阶段交接须为列表')
        active = {task.task_id: task for job, (_, task) in running.items() if not job.done()}
        journal = getattr(self.ctx, 'journal', None)
        accepted = []
        for item in items:
            task = active.get(item.get('task_id')) if isinstance(item, dict) else None
            if (task is None or not callable(getattr(self.ctx.agents[task.agent_type], '_finish_stage_handoff', None))
                    or item.get('status') not in {'completed', 'partial', 'blocked'}
                    or not isinstance(item.get('reason'), str) or not item['reason'].strip()):
                raise SpiritScoutError('阶段交接对象或状态无效')
            refs = item.get('evidence_refs', [])
            owner_ids = {task.task_id}
            source = task.payload.get('continue_from') or {}
            worker = self.ctx.agents[task.agent_type]
            if journal and source.get('task_id') and callable(getattr(worker, '_conversation_identity', None)):
                checkpoint = journal.latest_checkpoint('ctf_conversation', f"{source['task_id']}:{source.get('route_id')}")
                saved = checkpoint.get('state') if checkpoint else None
                if isinstance(saved, dict) and saved.get('conversation_identity') == worker._conversation_identity(task):
                    owner_ids.add(source['task_id'])
            rows = {ref: journal.invocation(ref) for ref in refs if isinstance(ref, str)} if journal and isinstance(refs, list) else {}
            if (not isinstance(refs, list) or any(not isinstance(ref, str) for ref in refs)
                    or any(not rows.get(ref) or rows[ref].get('task_id') not in owner_ids for ref in refs)
                    or (item['status'] == 'completed' and (not refs or any(
                        rows[ref]['execution_status'] != 'succeeded' for ref in refs)))):
                raise SpiritScoutError('阶段交接须引用该任务实际执行证据；完成阶段不能引用失败或未知执行')
            for field in ('resolved_unknowns', 'remaining_unknowns'):
                if not isinstance(item.get(field, []), list) or any(not isinstance(v, str) for v in item.get(field, [])):
                    raise SpiritScoutError('阶段交接的已解决与剩余未知须为文本列表')
            accepted.append((task.task_id, {key: copy.deepcopy(item.get(key, [])) for key in (
                'status', 'reason', 'evidence_refs', 'resolved_unknowns', 'remaining_unknowns')}))
        return accepted

    async def _run_investigation(self, state: dict) -> dict:
        ctx = self.ctx
        ctx.extra['execution_style'] = 'continuous'
        dag = TaskDAG.from_dict(state['dag'])
        running: dict[asyncio.Task, tuple[dict, Task]] = {}
        questions: set[asyncio.Task] = set()
        planning: asyncio.Task | None = None
        provisioning: asyncio.Task | None = None
        controls: set[asyncio.Task] = set()
        closing: dict[str, asyncio.Task] = {}
        next_close: dict[str, float] = {}
        next_provision = 0.0
        platform = ctx.extra.get('platform')
        progress_gate = SupervisionGate()
        execution_feedback = InvestigationFeedback(self._EXECUTION_FEEDBACK_INTERVAL)
        task_ids: list[str] = []
        pending = {'resume' if state.get('replan_requested') else 'start'}
        revision = self._user_input_revision()
        next_check: float | None = None
        feed: list[dict] = []
        planned_revision = revision
        planned_guidance: list[dict] = []
        planned_feedback: dict[str, str] = {}
        planned_reviews: dict[str, str] = {}
        notified_reviews: dict[str, str] = {}
        notified_models: dict[str, str] = {}
        model_capabilities: dict[str, set[str]] = {}
        model_review_revision = planned_model_review_revision = 0
        rejected_states: set[str] = set()
        notified_guidance: set[str] = set()
        completed_challenges: set[str] = set()
        catalog_version = 0
        verification_status: dict = {}
        state['execution_style'] = 'continuous'
        state['investigation_updates'] = 0

        def save(phase: str) -> None:
            state['dag'] = dag.to_dict()
            ctx.extra['investigation_state'] = {'status': phase,
                'updates': state['investigation_updates'], 'active_tasks': len(running),
                'provisioning': provisioning is not None, 'closing_instances': sorted(closing)}
            self._write_dag_snapshot(dag)
            journal = getattr(ctx, 'journal', None)
            if journal is not None:
                journal.checkpoint('master', 'master', f'investigation_{phase}', dict(state))

        def correction_needed(error: str) -> bool:
            # 新的机械失败是有效反馈；同一现场同一错误不靠计时器反复消耗模型。
            from spiritscout.agents.master.research_plan import contract_basis

            fingerprint = SupervisionGate._digest([
                self._user_input_revision(), error,
                [(node.node_id, node.status.value, node.depends_on, contract_basis(node),
                  (node.meta.get('evidence_review') or {}).get('token')) for node in dag.all_nodes()]])
            if fingerprint in rejected_states:
                return False
            rejected_states.add(fingerprint)
            pending.add('decision_rejected')
            return True

        async def run_task(spec: dict, task: Task) -> tuple[str, TaskStatus]:
            return await self._execute_dispatched_task(spec, task)

        def launch(spec: dict, task: Task) -> None:
            state['tasks_dispatched'].append(spec)
            task_ids.append(task.task_id)
            running[asyncio.create_task(run_task(spec, task))] = (spec, task)

        async def apply_controls(decision: dict, input_revision: str) -> None:
            nonlocal provisioning
            if self._user_input_revision() != input_revision:
                pending.add('user_input')
                return
            # 先冻结节点并收口执行者，再关闭实例；等待清理不会阻塞主控接收消息。
            known = set(self._challenge_states(dag))
            retried = {str(item.get('id') if isinstance(item, dict) else item)
                       for item in decision.get('retry_challenges', [])}
            deferred = [item for item in decision.get('defer_challenges', []) if isinstance(item, dict)
                        and str(item.get('id') or '') in known - retried]
            cancel_ids = {str(item.get('id') or '') for item in deferred
                          if item.get('cancel_running') is True or item.get('release_instance') is True}
            immediate = {**decision, 'defer_challenges': [{**item, 'release_instance': False,
                'cancel_running': item.get('cancel_running') is True or item.get('release_instance') is True}
                for item in deferred]}
            await self._apply_competition_decisions(dag, immediate)
            jobs = []
            for job, (spec, task) in list(running.items()):
                if str((task.payload.get('challenge') or {}).get('id', '')) in cancel_ids:
                    job.cancel()
                    jobs.append(job)
                    running.pop(job)
            if provisioning is not None and any(node.status == TaskStatus.CANCELLED
                    and str((node.meta.get('challenge') or {}).get('id') or '') in cancel_ids
                    for node in dag.all_nodes()):
                provisioning.cancel()
                jobs.append(provisioning)
                provisioning = None
            await asyncio.gather(*jobs, return_exceptions=True)
            for item in deferred:
                cid = str(item.get('id') or '')
                if platform is not None and item.get('release_instance') is True and cid in self._challenge_states(dag):
                    if self._user_input_revision() != input_revision:
                        pending.add('user_input')
                        break
                    await platform.close_instance(cid, reason=str(item.get('reason') or '模型明确释放现场'))

        async def cancel_completed() -> None:
            nonlocal completed_challenges
            solved = set(self._flag_solved_ids())
            if solved != completed_challenges:
                completed_challenges = solved
                pending.add('answer_state_changed')
            for job, (spec, task) in list(running.items()):
                if str((task.payload.get('challenge') or {}).get('id', '')) in solved:
                    terminal = {TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.PRUNED}
                    # 平台回执可能先于外层 join 唤醒；已完成的执行者只等待真实清理，不撤销其回执。
                    if not job.done() and task.status not in terminal:
                        job.cancel()
                    await asyncio.gather(job, return_exceptions=True)
                    if not job.cancelled() and job.exception() is None:
                        node_id, status = job.result()
                        dag.mark(node_id, status)
                    else:
                        dag.mark(spec['node_id'], task.status if task.status in terminal else TaskStatus.CANCELLED)
                    running.pop(job)
            for node in dag.all_nodes():
                if node.status == TaskStatus.PENDING and str((node.meta.get('challenge') or {}).get('id', '')) in solved:
                    dag.mark(node.node_id, TaskStatus.CANCELLED)

        save('starting')
        try:
            while True:
                await self._gate_wait()
                for job in list(controls):
                    if job.done():
                        controls.remove(job)
                        job.result()
                        pending.add('lifecycle_changed')
                for cid, job in list(closing.items()):
                    if job.done():
                        closing.pop(cid)
                        try:
                            job.result()
                        except Exception as exc:  # noqa: BLE001 —— 回收故障留痕，实际名额仍由平台控制
                            ctx.audit.log('platform.fact', self.agent_id, {
                                'action': 'release_failed', 'challenge': cid, 'error': str(exc)[:200]})
                        next_close[cid] = time.monotonic() + self._QUEUE_RETRY_INTERVAL
                if provisioning is not None and provisioning.done():
                    result = provisioning.result()
                    provisioning = None
                    next_provision = time.monotonic() + (0 if result['tasks_dispatched'] else self._QUEUE_RETRY_INTERVAL)
                    save('running')
                for job in [job for job in running if job.done()]:
                    running.pop(job)
                    node_id, status = job.result()
                    dag.mark(node_id, status)
                    pending.add(f'task_completed:{node_id}')
                    save('running')
                for job in list(questions):
                    if job.done():
                        questions.remove(job)
                        job.result()
                        pending.add('user_answered')
                await cancel_completed()
                from spiritscout.agents.master.research_plan import refresh_evidence

                reviews = refresh_evidence(dag, ctx.blackboard)
                from spiritscout.blackboard.research import (
                    snapshot as research_snapshot,
                )

                models = research_snapshot(ctx.blackboard)['items']
                model_versions, capabilities = {}, {}
                critical_change = False
                for item in models:
                    key = item['blackboard_ref']['record_id']
                    signature = SupervisionGate._digest([item['blackboard_ref']['version'], item['basis_changes']])
                    capabilities[key] = {ref.rpartition('@')[0] if ref.rpartition('@')[2].isdigit() else ref
                                         for ref in item['capability_refs']}
                    withdrawn = model_capabilities.get(key, set()) - capabilities[key]
                    if signature != notified_models.get(key) and (item['basis_changes'] or withdrawn):
                        critical_change = True
                    model_versions[key] = signature
                if critical_change:
                    pending.add('research_model_changed')
                    model_review_revision += 1
                # 正常建模和补齐缺口只同步现场；依据变化或撤回能力才自动请老师复核。
                notified_models, model_capabilities = model_versions, capabilities
                review_tokens = {key: value['token'] for key, value in reviews.items()}
                changed_reviews = {key: value for key, value in reviews.items()
                                   if notified_reviews.get(key) != value['token']}
                if changed_reviews:
                    pending.add('evidence_changed')
                    for key, review in changed_reviews.items():
                        for task_id in dag.get(key).task_ids:
                            ctx.ring.advise(task_id, '计划依据发生变化，请复核相关前提；变化本身不表示原结论错误。' +
                                            json.dumps(review, ensure_ascii=False), '运行时引用版本检查')
                    ctx.audit.log('decision.change', self.agent_id, {
                        'action': 'evidence_review_required', 'nodes': list(changed_reviews)})
                    save('running')
                notified_reviews = review_tokens
                info = self._refresh_competition_catalog()
                if info.get('version', 0) != catalog_version:
                    catalog_version = info.get('version', 0)
                    pending.add('catalog_changed')
                if platform is not None and getattr(platform, 'continuous', False):
                    for cid in platform.active_instance_ids() & completed_challenges:
                        if cid not in closing and time.monotonic() >= next_close.get(cid, 0):
                            closing[cid] = asyncio.create_task(platform.close_instance(cid, reason='平台已确认整题完成'))
                if (provisioning is None and not controls and time.monotonic() >= next_provision
                        and any(platform is None or not getattr(platform, 'continuous', False)
                                or not platform.owns(str((node.meta.get('challenge') or {}).get('id') or ''))
                                or platform.can_start_instance(str((node.meta.get('challenge') or {}).get('id') or ''))
                                for node in dag.ready_nodes())):
                    provisioning = asyncio.create_task(self._meta_plan({**state, 'dag': dag.to_dict(),
                                          '_dispatch_user_revision': self._user_input_revision()}, dispatch_only=True,
                                          live_dag=dag, on_dispatch=launch, blocked_challenge_ids=set(closing)))
                progress = self._progress_digest(task_ids, include_supervision=True)
                if execution_feedback.poll(progress, getattr(ctx, 'journal', None)):
                    pending.add('assistance_needed')
                requests = [item for task in progress['tasks'] for item in task.get('assistance_requests', [])]
                notified_guidance.intersection_update(item['id'] for item in requests)
                if any(item['id'] not in notified_guidance for item in requests):
                    pending.add('guidance_requested')
                if progress_gate.ready(progress, None, ctx.ring, milestones_only=True, guidance_only=True):
                    pending.add('investigation_changed')
                current = self._user_input_revision()
                if current != revision:
                    revision = current
                    pending.add('user_input')
                    if planning is not None:
                        planning.cancel()
                        await asyncio.gather(planning, return_exceptions=True)
                        planning = None
                counts = getattr(ctx.blackboard, 'status_counts', None)
                if callable(counts):
                    current_verification = counts(BlackboardLayer.VULN)
                    if current_verification != verification_status:
                        verification_status = current_verification
                        pending.add('verification_changed')
                if next_check is not None and time.monotonic() >= next_check:
                    next_check = None
                    pending.add('requested_recheck')
                if (ctx.enable_llm_planning and planning is None and not running and not provisioning
                        and not questions and not controls and not closing and next_check is None
                        and not dag.ready_nodes() and any(node.status == TaskStatus.PENDING for node in dag.all_nodes())):
                    error = ('当前没有可运行执行者，待执行节点的依赖或证据复核尚未满足；'
                             '请修订原计划、补充能推进验证的任务，或明确澄清缺失信息。')
                    self._record_plan_result(state['round_no'], [], [], rejected=error)
                    if not correction_needed(error) and not pending:
                        raise SpiritScoutError('主控未修复已反馈的计划阻塞，当前现场已保存，不能以空等冒充继续研究')
                if not running and not questions and not provisioning and not controls and not closing and (pending or not ctx.enable_llm_planning):
                    view = ctx.convergence.aggregate_round_view(state['round_no'])
                    manager = ctx.extra.get('flag_manager')
                    if manager is not None:
                        view['flags'] = manager.stats()
                    if not ctx.extra.get('user_inbox') and self._flag_hard_stop(view, dag):
                        state['stop_reason'] = '当前题目目标已完成'
                        break
                    if (not ctx.enable_llm_planning and not dag.ready_nodes()
                            and (state['tasks_dispatched'] or not pending)):
                        state['stop_reason'] = '已配置的调查任务结束，未启用模型继续规划'
                        break
                if planning is None and pending:
                    feed = self._drain_user_feed()
                    # 收取消息也会将尚未登记的入口消息写入世界状态。
                    revision = planned_revision = self._user_input_revision()
                    state['dag'] = dag.to_dict()
                    planned_guidance = copy.deepcopy(requests)
                    planned_feedback = feedback_revisions(progress)
                    planned_reviews = dict(review_tokens)
                    planned_model_review_revision = model_review_revision
                    notified_guidance.update(item['id'] for item in planned_guidance)
                    execution_feedback.consumed()
                    if ctx.enable_llm_planning:
                        planning = asyncio.create_task(self._llm_investigation(
                            copy.deepcopy(state), progress, sorted(pending), copy.deepcopy(feed)))
                    else:
                        plan, _ = self._non_llm_plan(state)
                        future = asyncio.get_running_loop().create_future()
                        future.set_result({**plan, 'action': 'continue', 'reason': '执行已配置调查任务'})
                        planning = future
                    pending.clear()
                    save('planning')
                if planning is not None and planning.done():
                    job, planning = planning, None
                    try:
                        decision = job.result()
                    except SpiritScoutError as exc:
                        for request in planned_guidance:
                            ctx.ring.finish_guidance(request['id'], error=f'主控本次答复失败：{str(exc)[:200]}')
                        ctx.audit.log('master.reply_failed', self.agent_id, {'error': str(exc)[:300]})
                        self._record_plan_result(state['round_no'], [], [], rejected=str(exc))
                        if correction_needed(str(exc)):
                            save('running')
                            continue
                        if not running:
                            raise
                        save('running')
                        continue
                    if self._user_input_revision() != planned_revision:
                        pending.add('user_input')
                        continue  # 新授权或目标到达后，旧决策不产生任何副作用。
                    if planned_reviews != review_tokens or planned_model_review_revision != model_review_revision:
                        pending.add('evidence_changed')
                        notified_guidance.difference_update(item['id'] for item in planned_guidance)
                        ctx.audit.log('decision.change', self.agent_id, {
                            'action': 'guidance_deferred', 'reason': '生成期间计划依据变化，旧决策未应用。'})
                        continue
                    active = self._progress_digest(task_ids)['tasks']
                    current_feedback = feedback_revisions({'tasks': active})
                    if any(tid in current_feedback and current_feedback[tid] != value
                           for tid, value in planned_feedback.items()):
                        # 异步决策依据已被执行者补充/纠正，不能把迟到提示重新送回去。
                        pending.add('feedback_changed')
                        notified_guidance.difference_update(item['id'] for item in planned_guidance)
                        ctx.audit.log('decision.change', self.agent_id, {
                            'action': 'guidance_deferred', 'reason': '生成期间收到新的执行者回执，旧提示未应用，依据新回执继续决策。'})
                        continue
                    raw_steering = decision.get('steering', [])
                    steering = self._target_steering(raw_steering, active)
                    if len(steering) != len(raw_steering):
                        error = '调查调整的收件任务已失效、不明确或仍有未收口指令，指导尚未应用，用户消息保留待处理'
                        if feed:
                            ctx.audit.log('master.reply_failed', self.agent_id, {'error': error})
                            if not running:
                                raise SpiritScoutError(error)
                            for request in planned_guidance:
                                ctx.ring.finish_guidance(request['id'], error='本次指令无法投递，主控未给出有效答复。')
                            save('running')
                            continue
                        ctx.audit.log('decision.change', self.agent_id, {'action': 'guidance_deferred', 'reason': error})
                    try:
                        answers, hints = self._mentor_outputs(decision, active, planned_guidance)
                        handoffs = self._stage_handoffs(decision.get('handoff_tasks', []), running)
                        nodes = self._resolve_plan_challenges(self._filter_plannable(decision.get('dag_nodes', [])))
                        for node in nodes:
                            effort = node.get('reasoning_effort', '')
                            if effort in {'low', 'medium', 'high', 'xhigh', 'max'}:
                                node.setdefault('meta', {})['reasoning_effort'] = effort
                            if type(node.get('max_routes')) is int and node['max_routes'] > 0:
                                node.setdefault('meta', {})['max_routes'] = node['max_routes']
                        result = dag.upsert_from_plan(nodes, state['round_no'], updates=decision.get('plan_updates', []))
                    except SpiritScoutError as exc:
                        for request in planned_guidance:
                            ctx.ring.finish_guidance(request['id'], error=f'主控本次答复未应用：{str(exc)[:200]}')
                        self._record_plan_result(state['round_no'], [], [], rejected=str(exc))
                        ctx.audit.log('decision.change', self.agent_id, {
                            'action': 'investigation_rejected', 'reason': str(exc)[:300]})
                        if feed:
                            ctx.audit.log('master.reply_failed', self.agent_id, {'error': str(exc)[:300]})
                        if correction_needed(str(exc)):
                            save('running')
                            continue
                        if not running:
                            raise
                        save('running')
                        # 相同现场的已知错误不再自动重调；新输入或现场变化仍可纠正。
                        continue
                    self._record_plan_result(state['round_no'], result.created, result.skipped)
                    if (ctx.enable_llm_planning and result.skipped and not result.created and not result.updated
                            and decision['action'] != 'finish'):
                        correction_needed('计划未落图：' + json.dumps(result.skipped, ensure_ascii=False, sort_keys=True))
                    for node_id in result.updated:
                        node = dag.get(node_id)
                        for _, task in running.values():
                            if task.task_id not in node.task_ids:
                                continue
                            contract = node.meta.get('investigation_contract', {})
                            if task.payload.get('investigation_contract', {}) == contract:
                                continue  # 排序、标题和确认记录不打断执行者的有效推理。
                            task.payload['investigation_contract'] = copy.deepcopy(contract)
                            task.payload['plan_revision'] = node.meta['plan_revision']
                            current_task = ctx.blackboard.read(BlackboardLayer.TASK_STATE, task.task_id) or {}
                            ctx.blackboard.write(BlackboardLayer.TASK_STATE, task.task_id,
                                {**current_task, 'task': task.model_dump(mode='json')},
                                updated_by=self.agent_id, agent_type=AgentType.MASTER)
                            ctx.ring.advise(task.task_id, '当前计划已修订：' + json.dumps({
                                'revision': node.meta['plan_revision'], 'reason': node.meta['plan_reason'],
                                'contract': task.payload['investigation_contract']}, ensure_ascii=False), '沿用当前现场，按新判据自主调整')
                    await self._apply_scanner_control(decision)
                    if any(decision.get(key) for key in ('retry_challenges', 'retain_instances', 'defer_challenges')):
                        controls.add(asyncio.create_task(apply_controls(decision, planned_revision)))
                    for item in steering:
                        ctx.ring.steer(item['agent'], item['hint'], task_id=item['task_id'],
                                       rationale=item['rationale'], supersedes=item.get('supersedes'))
                    for identifier, hint in answers:
                        ctx.ring.finish_guidance(identifier, hint=hint)
                    for task_id, hint, rationale in hints:
                        ctx.ring.advise(task_id, hint, rationale)
                    for task_id, handoff in handoffs:
                        ctx.ring.request_stage_handoff(task_id, handoff)
                    for request in planned_guidance:
                        if request['id'] not in {identifier for identifier, _ in answers}:
                            ctx.ring.finish_guidance(request['id'], error='主控未返回该问题的有效提示；保留原研究现场。')
                    execution_feedback.settled(changed=bool(result.created or result.updated or steering or handoffs or answers or hints
                        or decision.get('questions') or decision.get('scan_control')
                        or decision.get('retry_challenges') or decision.get('defer_challenges')))
                    self._accept_investigation_feed(feed, str(decision.get('reply', '')).strip())
                    state['investigation_updates'] += 1
                    state['replan_requested'] = False
                    ctx.audit.log('decision.change', self.agent_id, {
                        'action': 'investigation_update', 'analysis': decision['reason'],
                        'new_nodes': [node.node_id for node in result.created],
                        'updated_nodes': result.updated,
                        'skipped_nodes': self._skip_digest(result.skipped), 'status': decision['action']})
                    if decision.get('questions'):
                        questions.add(asyncio.create_task(self._ask_user_from_review(decision)))
                    delay = decision.get('recheck_after_seconds')
                    next_check = time.monotonic() + delay if type(delay) in {int, float} and math.isfinite(delay) and delay > 0 else None
                    if decision['action'] == 'finish':
                        state['stop_reason'] = decision['reason']
                        break
                    save('running' if running or dag.ready_nodes() else 'waiting')
                waiters = set(running) | questions | controls | set(closing.values())
                if provisioning is not None:
                    waiters.add(provisioning)
                if planning is not None:
                    waiters.add(planning)
                if waiters:
                    await asyncio.wait(waiters, timeout=self._INVESTIGATION_INTERVAL,
                                       return_when=asyncio.FIRST_COMPLETED)
                else:
                    await asyncio.sleep(self._INVESTIGATION_INTERVAL)
        finally:
            work = (set(running) | questions | controls | set(closing.values())
                    | ({planning} if planning is not None else set())
                    | ({provisioning} if provisioning is not None else set()))
            for job in work:
                if not job.done():
                    job.cancel()
            await asyncio.gather(*work, return_exceptions=True)
            for job, (spec, task) in running.items():
                if not job.cancelled() and job.exception() is None:
                    node_id, status = job.result()
                    dag.mark(node_id, status)
                else:
                    dag.mark(spec['node_id'], TaskStatus.CANCELLED)
            running.clear()
            provisioning = None
            controls.clear()
            closing.clear()
            for node in dag.all_nodes():
                if node.status in {TaskStatus.PENDING, TaskStatus.DISPATCHED}:
                    dag.mark(node.node_id, TaskStatus.CANCELLED)
            state['dag'] = dag.to_dict()
            save('finished' if state.get('stop_reason') else 'interrupted')
        await self._platform_release()
        return {**state, 'continue_iteration': False}
