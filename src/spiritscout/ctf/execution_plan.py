"""执行者自己的工作清单；与主控派工和公开正文分开持久化。"""
from __future__ import annotations

import copy
import hashlib
import json

from spiritscout.core.exceptions import VersionConflict
from spiritscout.core.models import BlackboardLayer

GUIDANCE = (
    '当前采用按需计划；旧版强制先列计划、绑定 _plan_item 和逐批计划反馈规则已取消。'
    '简单读取、侦察和直接验证自主执行，不必先列计划，也不必为每批工具绑定计划项或评估整份清单。'
    '需要多个竞争假设、依赖实验、长期等待或接续研究时，在当前回复用 update_plan(start) 启用阶段计划。'
    '启用后只在事项完成/受阻/撤回、研究问题改变或等待、恢复、交接、收尾等关键边界对账。'
    '有计划时，公开说明改变研究意图用 exploration.intent 显式标注；不从自然语言推断完成。'
    '不要把已满足判据的事项长期挂 running；阶段结束或研究问题改变时，同批 transition 提交旧项状态、结论和新清单。'
    '若边界评估认为当前阶段仍需继续，用 review(reason,remaining_unknowns) 说明未满足的具体判据；无需逐批 review。'
    '首次 start 携带 revision=0,stage:{id,goal},items；只列当前小阶段，不预排整题直至答案。'
    '阶段内 advance(revision,changes:[{id,status,reason,evidence_refs}])，done 引用本任务已有 invocation_id，不为勾选重做实验。'
    'transition(revision,items:旧阶段最终清单,summary:{proven,unknowns,reason,evidence_refs},'
    'next_stage:{id:新ID,goal,items}) 原子归档并建立下一阶段；未完成旧项明确 blocked/withdrawn。'
    '复杂工作变简单时可 suspend(reason) 暂停计划，自主继续；需要时 resume(reason) 接续。'
    '最终目标验证项可用 completion_event=goal_confirmed，由真实目标回执完成；普通工具成功不自动勾选。'
    '工具和计划可在同一批提出，不增加一次模型评估，不为计划请求主控。阶段数、轮次和调查时长不限。'
)

SCHEMA = {'type': 'function', 'function': {'name': 'update_plan',
    'description': '复杂任务按需启用滚动计划，简单探索无需调用。start 列当前阶段，advance 更新事项，transition 以证据交接下一清单；review 仅在关键边界说明继续理由，suspend/resume 暂停或接续，read 回读历史。更新携带 revision，首次为0，可与下一实验同批调用；无需主控介入。',
    'parameters': {'type': 'object', 'properties': {
        'action': {'type': 'string', 'enum': ['read', 'update', 'start', 'advance', 'transition', 'review', 'suspend', 'resume']},
        'revision': {'type': 'integer', 'minimum': 0},
        'items': {'type': 'array', 'items': {'type': 'object', 'properties': {
            'id': {'type': 'string'}, 'title': {'type': 'string'}, 'success_criteria': {'type': 'string'},
            'status': {'type': 'string', 'enum': ['pending', 'running', 'done', 'blocked', 'withdrawn']},
            'completion_event': {'type': 'string', 'enum': ['goal_confirmed']},
            'reason': {'type': 'string'}, 'evidence_refs': {'type': 'array', 'items': {'type': 'string'}}},
            'required': ['id', 'title', 'success_criteria', 'status']}}}, 'required': ['action']}}}


ITEM_SCHEMA = SCHEMA['function']['parameters']['properties']['items']['items']
STAGE_SCHEMA = {'type': 'object', 'properties': {'id': {'type': 'string'}, 'goal': {'type': 'string'},
    'items': {'type': 'array', 'items': ITEM_SCHEMA}}, 'required': ['id', 'goal']}
SCHEMA['function']['parameters']['properties'].update({
    'reason': {'type': 'string'},
    'remaining_unknowns': {'type': 'array', 'items': {'type': 'string'}},
    'stage_id': {'type': 'string', 'description': 'read 时读取指定历史阶段'},
    'stage': STAGE_SCHEMA, 'next_stage': STAGE_SCHEMA,
    'changes': {'type': 'array', 'items': {**ITEM_SCHEMA, 'required': ['id']}},
    'summary': {'type': 'object', 'properties': {
        'proven': {'type': 'array', 'items': {'type': 'string'}},
        'unknowns': {'type': 'array', 'items': {'type': 'string'}},
        'reason': {'type': 'string'}, 'evidence_refs': {'type': 'array', 'items': {'type': 'string'}}},
        'required': ['proven', 'unknowns', 'reason', 'evidence_refs']}})


def public_plan(plan: dict) -> dict:
    return {**{key: value for key, value in plan.items() if key != 'history'},
            **({'archived_stages': len(plan['history']), 'recent_stages': [
                {'id': row['stage']['id'], 'goal': row['stage']['goal']} for row in plan['history'][-4:]],
                'history_access': 'read(stage_id) 取完整阶段；完整历史仍保存在计划记录中，正文未截断'}
               if plan.get('history') else {})}


def validate_stage(stage) -> dict:
    if not isinstance(stage, dict) or any(not isinstance(stage.get(k), str) or not stage[k].strip()
                                         or len(stage[k]) > 2000 for k in ('id', 'goal')):
        raise ValueError('阶段须有稳定 id 和当前阶段 goal')
    return {'id': stage['id'], 'goal': stage['goal'], 'status': 'running'}


def validate_summary(summary, journal, task_id: str, route_id: str, owners=None) -> dict:
    if (not isinstance(summary, dict) or set(summary) - {'proven', 'unknowns', 'reason', 'evidence_refs'}
            or not isinstance(summary.get('reason'), str) or not summary['reason'].strip() or len(summary['reason']) > 2000):
        raise ValueError('交接须说明结论与转向原因')
    for field in ('proven', 'unknowns', 'evidence_refs'):
        if not isinstance(summary.get(field), list) or len(summary[field]) > 100 or any(
                not isinstance(value, str) or not value.strip() or len(value) > 2000 for value in summary[field]):
            raise ValueError('交接须列 proven、unknowns 和 evidence_refs')
    if summary['proven'] and not summary['evidence_refs']:
        raise ValueError('已证实条件须有实际执行依据')
    for ref in summary['evidence_refs']:
        record = journal.invocation(ref) if journal is not None else None
        if not record or (record.get('task_id'), record.get('route_id')) not in (owners or {(task_id, route_id)}) or record.get('execution_status') not in {'succeeded', 'failed', 'cancelled', 'unknown', 'denied'}:
            raise ValueError('交接依据须属于当前任务路线的已结束执行')
    return copy.deepcopy(summary)


def key(task_id: str, route_id: str) -> str:
    return 'executor-plan:' + hashlib.sha256(json.dumps([task_id, route_id]).encode()).hexdigest()[:32]


def read(bb, task_id: str, route_id: str) -> dict:
    return (bb.read(BlackboardLayer.TASK_STATE, key(task_id, route_id)) or {}) if bb is not None else {}


def validate_items(items, old: dict, journal, task_id: str, route_id: str, owners=None) -> list[dict]:
    items = copy.deepcopy(items)
    if not isinstance(items, list) or not items or len(items) > 100:
        raise ValueError('items 须为非空清单，最多 100 项')
    ids = set()
    for row in items:
        if not isinstance(row, dict) or set(row) - {'id', 'title', 'success_criteria', 'status', 'reason', 'evidence_refs', 'completion_event'}:
            raise ValueError('计划项字段无效')
        if any(not isinstance(row.get(k), str) or not row[k].strip() or len(row[k]) > 2000
               for k in ('id', 'title', 'success_criteria')) or row['id'] in ids:
            raise ValueError('计划项须有唯一非空 id、标题和完成判据')
        ids.add(row['id'])
        status = row.get('status')
        if not isinstance(row.get('completion_event', ''), str) or row.get('completion_event', '') not in {'', 'goal_confirmed'}:
            raise ValueError('completion_event 仅支持实际目标确认')
        if not isinstance(status, str) or status not in {'pending', 'running', 'done', 'blocked', 'withdrawn'}:
            raise ValueError('计划状态无效')
        if not isinstance(row.get('reason', ''), str) or len(row.get('reason', '')) > 2000:
            raise ValueError('reason 须为文本')
        prior = old.get(row['id'])
        if prior is None and status not in {'pending', 'running'}:
            raise ValueError('新项先列为 pending/running，不能事后补造完成项')
        changed_contract = prior and any(prior[k] != row[k] for k in ('title', 'success_criteria'))
        if changed_contract and status == 'done':
            raise ValueError('完成判据改变后须重新打开计划项验证')
        if (status in {'done', 'blocked', 'withdrawn'} or changed_contract
                or prior and prior['status'] == 'done' and status != 'done') and not row.get('reason', '').strip():
            raise ValueError('完成、受阻、撤回或修订须说明理由')
        refs = row.get('evidence_refs', [])
        if not isinstance(refs, list) or len(refs) > 32 or any(not isinstance(ref, str) for ref in refs):
            raise ValueError('evidence_refs 须为执行 ID 列表')
        if status == 'done' and row != prior:
            if prior['status'] == 'pending':
                raise ValueError('计划项须先进入 running，再依据结果标完成')
            if not refs:
                raise ValueError('完成须引用实际执行证据')
            for ref in refs:
                evidence = journal.invocation(ref) if journal is not None else None
                if (not evidence or (evidence.get('task_id'), evidence.get('route_id')) not in (owners or {(task_id, route_id)})
                        or evidence.get('execution_status') not in {'succeeded', 'failed', 'cancelled', 'unknown', 'denied'}):
                    raise ValueError('完成证据须为本任务本路线已有的执行记录')
    if set(old) - ids:
        raise ValueError('不能删除旧项；无效方向请标 withdrawn 并说明原因')
    if sum(row['status'] == 'running' for row in items) > 1:
        raise ValueError('本路线同时只标记一个当前执行项；独立并行工作由各路线维护清单')
    return items


def execute(bb, journal, args: dict, *, task_id: str, route_id: str, actor: str) -> dict:
    if bb is None:
        return {'ok': False, 'error': '计划存储不可用，未执行操作'}
    current = read(bb, task_id, route_id)
    if args.get('action') == 'read':
        if args.get('stage_id'):
            archived = next((row for row in current.get('history', []) if row['stage']['id'] == args['stage_id']), None)
            return {'ok': archived is not None, 'stage': archived, 'revision': current.get('revision', 0)}
        return {'ok': True, 'plan': public_plan(current), 'revision': current.get('revision', 0)}
    try:
        if (not isinstance(args.get('action'), str) or args.get('action') not in {'update', 'advance', 'transition', 'start', 'review', 'suspend', 'resume'}
                or type(args.get('revision')) is not int):
            raise ValueError('更新须携带当前 revision')
        versioned = bb.read_versioned(BlackboardLayer.TASK_STATE, key(task_id, route_id))
        current = versioned[0] if versioned else {}
        if args['revision'] != current.get('revision', 0):
            raise ValueError('计划版本已变化，请先 read 再修订')
        action = args['action']
        owners = {(task_id, route_id)}
        origin = current.get('origin') or {}
        if origin.get('task_id') and origin.get('route_id'):
            owners.add((origin['task_id'], origin['route_id']))
        if action in {'review', 'suspend', 'resume'}:
            if not current:
                raise ValueError('当前未启用计划，普通工作可直接执行；复杂任务先 start')
            reason = args.get('reason')
            if not isinstance(reason, str) or not reason.strip() or len(reason) > 2000:
                raise ValueError('边界对账或暂停/接续须说明原因')
            result = copy.deepcopy(current)
            if action == 'review':
                unknowns = args.get('remaining_unknowns')
                if not isinstance(unknowns, list) or not unknowns or any(not isinstance(v,str) or not v.strip() or len(v)>2000 for v in unknowns):
                    raise ValueError('继续当前阶段须明确剩余未知；已完成请 advance/transition，计划不再适用可 suspend')
                if not any(row['status']=='running' for row in current['items']):
                    raise ValueError('当前没有进行项，请 advance/transition 或 suspend')
                result['review'] = {'reason': reason, 'remaining_unknowns': unknowns}
                if result == current:
                    return {'ok':True,'plan':public_plan(current),'changed':False}
            else:
                result['enabled'] = action == 'resume'
                result['activation_reason'] = reason
            result['revision'] += 1
            bb.write(BlackboardLayer.TASK_STATE, key(task_id,route_id), result,
                     updated_by=actor, expected_version=versioned[1])
            return {'ok':True, 'plan':public_plan(result), 'changed':True}
        stage = copy.deepcopy(current.get('stage'))
        history = copy.deepcopy(current.get('history', []))
        old = {row['id']: row for row in current.get('items', [])}
        incoming = args.get('items')
        if action == 'start' and incoming is None and isinstance(args.get('stage'), dict):
            incoming = args['stage'].get('items')
        if action == 'advance':
            incoming = copy.deepcopy(current.get('items', []))
            changes = args.get('changes')
            if not isinstance(changes, list) or not changes:
                raise ValueError('advance 须提供非空 changes')
            seen = set()
            for patch in changes:
                if (not isinstance(patch, dict) or not isinstance(patch.get('id'), str)
                        or patch['id'] not in old or patch['id'] in seen):
                    raise ValueError('changes 须引用当前阶段唯一事项 ID')
                seen.add(patch['id'])
                incoming = [{**row, **patch} if row['id'] == patch['id'] else row for row in incoming]
        items = validate_items(incoming if incoming is not None else current.get('items'), old,
                               journal, task_id, route_id, owners)
        if (stage and old and all(row['status'] in {'done', 'blocked', 'withdrawn'} for row in old.values())
                and action != 'transition' and any(row['id'] not in old for row in items)):
            raise ValueError('本阶段事项已结算；新工作须依据阶段结论通过 transition 建立下一清单')
        if action == 'start':
            if current:
                raise ValueError('已有清单请更新或用 transition 交接，不能覆盖旧阶段')
            stage = validate_stage(args.get('stage'))
        elif action == 'transition':
            if not current:
                raise ValueError('没有当前阶段可交接')
            if any(row['status'] in {'pending', 'running'} for row in items):
                raise ValueError('先结算当前事项；未解决项明确 blocked/withdrawn，不能自动勾选')
            summary = validate_summary(args.get('summary'), journal, task_id, route_id, owners)
            final_status = ('withdrawn' if all(row['status'] == 'withdrawn' for row in items)
                            else 'blocked' if any(row['status'] == 'blocked' for row in items) else 'completed')
            archived = {'stage': {**(stage or {'id': 'legacy', 'goal': '旧版清单'}), 'status': final_status},
                        'items': items, 'summary': summary, 'revision': current['revision']}
            next_stage = args.get('next_stage')
            if next_stage is not None:
                stage = validate_stage(next_stage)
                if stage['id'] in {row['stage']['id'] for row in [*history, archived]}:
                    raise ValueError('下一阶段须使用新的稳定 ID')
                items = validate_items(next_stage.get('items'), {}, journal, task_id, route_id)
            else:
                stage = archived['stage']
            if current.get('stage', {}).get('status') not in {'completed', 'blocked', 'withdrawn'}:
                history.append(archived)
        elif args.get('stage') is not None:
            requested = validate_stage(args['stage'])
            if stage and requested != stage:
                raise ValueError('更换阶段须使用 transition，保留结论与历史')
            stage = requested
        if current.get('stage', {}).get('status') in {'completed', 'blocked', 'withdrawn'} and action != 'transition':
            raise ValueError('已收口阶段不能继续操作，请依据结论交接下一阶段')
        if current.get('items') == items and current.get('stage') == stage and action != 'transition':
            return {'ok': True, 'plan': public_plan(current)}
        result = {'kind': 'executor_plan', 'task_id': task_id, 'route_id': route_id,
                  'revision': args['revision'] + 1, 'items': items, 'enabled': True,
                  **({'stage': stage} if stage else {}), **({'history': history} if history else {}),
                  **({'origin': current['origin']} if current.get('origin') else {})}
        bb.write(BlackboardLayer.TASK_STATE, key(task_id, route_id), result,
                 updated_by=actor, expected_version=versioned[1] if versioned else 0)
        return {'ok': True, 'plan': public_plan(result), 'changed': True}
    except (ValueError, VersionConflict) as exc:
        return {'ok': False, 'error': str(exc), 'revision': current.get('revision', 0)}


def gate(plan: dict, name: str, args: dict) -> str:
    """只在启用计划后的收尾边界校验；普通实验不受计划门控。"""
    if not plan or not plan.get('enabled', True) or name not in {'record_answer','submit_flag','finish_challenge'}:
        return ''
    remaining=[row for row in plan['items'] if row['status'] not in {'done','withdrawn'}]
    if not remaining or all(row['status']=='running' and row.get('completion_event')=='goal_confirmed' for row in remaining):
        return ''
    if name=='finish_challenge' and args.get('complete') is False and all(row['status']=='blocked' for row in remaining):
        return ''
    return '已启用的计划在收尾边界尚未对账：advance/transition 如实结算；计划不再适用可 suspend。无需重做实验或请求主控。'


def boundary(plan: dict, state: dict, kind: str, scope: str = '') -> str:
    if not plan or not plan.get('enabled', True):
        return ''
    token=json.dumps([plan.get('stage',{}).get('id','legacy'),kind,scope],ensure_ascii=False)
    accepted=state.get('plan_boundary_reviews',{})
    if accepted.get(token) or state.pop('plan_boundary_preapproved',False):
        accepted[token]=True
        state['plan_boundary_reviews']=accepted
        state.pop('plan_pending_boundary',None)
        return ''
    state['plan_pending_boundary']={'kind':kind,'scope':scope,'token':token}
    return '计划已启用，当前到达 '+kind+' 边界：用 review 明确剩余未知，或 advance/transition 更新阶段；也可 suspend 后自主执行。可与下一动作同批，无需主控。'


def acknowledge_boundary(state: dict, action: str, changed: bool, plan: dict | None = None) -> None:
    if (not changed and action != 'review') or action == 'read':
        return
    pending=state.pop('plan_pending_boundary',None)
    if pending:
        token=pending.get('token') or json.dumps([(plan or {}).get('stage',{}).get('id','legacy'),
            pending['kind'],pending.get('scope','')],ensure_ascii=False)
        state.setdefault('plan_boundary_reviews',{})[token]=True
    elif action in {'review','advance','transition','resume'}:
        state['plan_boundary_preapproved']=True


def view(bb) -> dict:
    items = []
    stages, history = [], []
    if bb is not None:
        records = bb.query(BlackboardLayer.TASK_STATE, limit=1000, data_filter=('kind', 'executor_plan'))
        # 接力后的副本是该分支的当前状态；源记录保留供证据回读，不重复计入面板。
        # 从已有 origin 关系派生，也能修正升级前已保存的接力记录。
        superseded = {
            key(origin['task_id'], origin['route_id'])
            for record in records
            if (origin := record['data'].get('origin'))
            and origin.get('task_id') and origin.get('route_id')
            and key(origin['task_id'], origin['route_id']) != record['record_id']
        }
        for record in records:
            if record['record_id'] in superseded:
                continue
            plan = record['data']
            if not plan.get('enabled', True):
                history.append({'id':record['record_id']+':paused','stage':{**plan.get('stage',{'id':'legacy','goal':'旧版清单'}),'status':'paused'},'items':plan['items'],'summary':{'reason':plan.get('activation_reason','计划已暂停'),'proven':[],'unknowns':[],'evidence_refs':[]}})
                history.extend({**row,'id':record['record_id']+':'+row['stage']['id']} for row in plan.get('history',[]))
                continue
            if plan.get('stage'):
                stages.append({**plan['stage'], 'id': record['record_id'] + ':' + plan['stage']['id'],
                               **({'review':plan['review']} if plan.get('review') else {})})
            history.extend({**row, 'id': record['record_id'] + ':' + row['stage']['id']} for row in plan.get('history', []))
            for row in plan['items']:
                items.append({**row, 'id': record['record_id'] + ':' + plan.get('stage', {}).get('id', 'legacy') + ':' + row['id'],
                              'task_id': plan['task_id'], 'route_id': plan['route_id'],
                              'revision': plan['revision']})
    return {'source': 'executor', 'items': items, 'stages': stages, 'history': history,
            'completed': sum(row['status'] == 'done' for row in items),
            'total': sum(row['status'] != 'withdrawn' for row in items)}


def confirm_goal(bb, task_id: str, route_id: str, *, receipt: str, actor: str, challenge_id: str) -> None:
    """仅由已验证目标的收尾路径调用，不从正文或通用工具成功推断完成。"""
    versioned = bb.read_versioned(BlackboardLayer.TASK_STATE, key(task_id, route_id)) if bb else None
    if not versioned:
        return
    plan, version = copy.deepcopy(versioned[0]), versioned[1]
    if not plan.get('enabled',True):
        return
    changed = False
    for row in plan['items']:
        if row['status'] == 'running' and row.get('completion_event') == 'goal_confirmed':
            row.update(status='done', reason=receipt, evidence_refs=['goal:' + challenge_id])
            changed = True
    if changed:
        if plan.get('stage') and all(row['status'] in {'done', 'withdrawn'} for row in plan['items']):
            plan['stage']['status'] = 'completed'
            plan.setdefault('history', []).append({'stage': copy.deepcopy(plan['stage']),
                'items': copy.deepcopy(plan['items']), 'revision': plan['revision'],
                'summary': {'proven': [receipt], 'unknowns': [], 'reason': receipt,
                            'evidence_refs': ['goal:' + challenge_id]}})
        plan['revision'] += 1
        bb.write(BlackboardLayer.TASK_STATE, key(task_id, route_id), plan,
                 updated_by=actor, expected_version=version)
