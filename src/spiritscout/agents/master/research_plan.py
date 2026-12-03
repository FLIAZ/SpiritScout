"""DAG 的可修订研究契约与证据新鲜度；不判断技术结论或指定研究步骤。"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from spiritscout.core.exceptions import SpiritScoutError
from spiritscout.core.models import BlackboardLayer, TaskStatus

TEXT_FIELDS = ('expected_information', 'decision_impact', 'next_minimal_experiment',
               'stop_condition', 'success_criteria', 'conditions')
LIST_FIELDS = ('remaining_unknowns', 'required_capabilities', 'capability_refs', 'evidence_refs')
ACTIVE = {TaskStatus.PENDING, TaskStatus.DISPATCHED, TaskStatus.RUNNING}
GUIDANCE = (
    '计划可附 priority:0–100、success_criteria、conditions、required_capabilities、capability_refs。'
    '原计划用 plan_updates:[{node_id,revision:plan_revision（缺省0）,reason,priority,上述契约字段,'
    'remaining_unknowns:[str],evidence_refs:[str],review_token:当前证据复核token（复核后）,'
    'retry:true（续作失败/撤回或待复核阶段）,withdraw:true（仅待执行或失败）}] 修订，不重复造节点。'
    'evidence_review 只表示依据变化；复核后决定保留结论、补实验或撤回。'
)


def contract_fields(spec: dict) -> dict:
    """新旧规划入口使用同一字段语义；缺省字段不改变旧契约。"""
    result = {}
    for key in (*TEXT_FIELDS, *LIST_FIELDS):
        if key not in spec:
            continue
        value = spec[key]
        if key in TEXT_FIELDS:
            if not isinstance(value, str) or len(value) > 2000:
                raise SpiritScoutError(f'规划字段 {key} 须为最多 2000 字符的文本')
            result[key] = value.strip()
        else:
            if not isinstance(value, list) or len(value) > 32 or any(
                    not isinstance(item, str) or not item.strip() or len(item) > 500 for item in value):
                raise SpiritScoutError(f'规划字段 {key} 须为最多 32 项非空文本列表')
            result[key] = list(dict.fromkeys(item.strip() for item in value))
    return result


def needs_review(node: Any) -> bool:
    review = node.meta.get('evidence_review') or {}
    return bool(review and review.get('token') != node.meta.get('evidence_ack'))


def contract_basis(node: Any) -> str:
    return _digest({field: value for field, value in (node.meta.get('investigation_contract') or {}).items()
                    if field in (*TEXT_FIELDS, *LIST_FIELDS, 'hypothesis_ref')})


def dependency_basis(dag: Any, node: Any) -> dict[str, str]:
    """绑定实际契约，标题、执行进度和确认回执不使下游无故失效。"""
    return {key: contract_basis(dag.get(key))
            for key in node.depends_on if dag.get(key) is not None}


def revise(dag: Any, updates: list[dict]) -> list[str]:
    if not isinstance(updates, list):
        raise SpiritScoutError('plan_updates 须为列表')
    if not updates:
        return []
    updated = []
    rebound = []
    for update in updates:
        if not isinstance(update, dict):
            raise SpiritScoutError('计划修订须为对象')
        if set(update) - set(TEXT_FIELDS) - set(LIST_FIELDS) - {
                'node_id', 'revision', 'reason', 'title', 'priority', 'depends_on', 'withdraw', 'retry', 'continue_from', 'review_token'}:
            raise SpiritScoutError('计划修订含未知字段')
        if any(key in update and type(update[key]) is not bool for key in ('withdraw', 'retry')):
            raise SpiritScoutError('withdraw/retry 须为布尔值')
        if not isinstance(update.get('node_id'), str) or not update['node_id'].strip():
            raise SpiritScoutError('计划修订须引用非空节点 ID')
        node = dag.get(update['node_id'])
        if node is None or node.node_id in updated:
            raise SpiritScoutError('计划修订节点不存在或同批重复')
        if type(update.get('revision')) is not int or update['revision'] != node.meta.get('plan_revision', 0):
            raise SpiritScoutError('计划版本已变化，请基于最新节点修订')
        reason = update.get('reason')
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 2000:
            raise SpiritScoutError('计划修订须说明原因，最多 2000 字符')
        if 'title' in update:
            if not isinstance(update['title'], str) or not update['title'].strip() or len(update['title']) > 2000:
                raise SpiritScoutError('计划标题须为非空文本')
            node.title = update['title'].strip()
        if 'priority' in update:
            if type(update['priority']) is not int or not 0 <= update['priority'] <= 100:
                raise SpiritScoutError('priority 须为 0–100 的整数，由模型按目标价值排序')
            node.meta['plan_priority'] = update['priority']
        if 'depends_on' in update:
            deps = update['depends_on']
            if (node.status != TaskStatus.PENDING or not isinstance(deps, list)
                    or any(not isinstance(ref, str) or dag.get(ref) is None for ref in deps)):
                raise SpiritScoutError('仅待执行节点可修订依赖，依赖须为现有节点 ID')
            node.depends_on = list(dict.fromkeys(deps))
            rebound.append(node)
        if update.get('withdraw') is True:
            if node.status not in {TaskStatus.PENDING, TaskStatus.FAILED}:
                raise SpiritScoutError('仅待执行或已失败计划可直接撤回；运行任务须通过阶段交接收口')
            node.status = TaskStatus.CANCELLED
            node.meta['cancel_reason'] = reason.strip()
        if update.get('retry') is True:
            if update.get('withdraw') is True or (node.status not in {TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.PRUNED}
                                                 and not (node.status == TaskStatus.DONE and needs_review(node))):
                raise SpiritScoutError('仅失败或撤回计划可明确续作')
            node.status = TaskStatus.PENDING
            node.meta.pop('cancel_reason', None)
        if 'continue_from' in update:
            source = update['continue_from']
            if not isinstance(source, dict) or any(not isinstance(source.get(key), str) or not source[key].strip()
                                                   for key in ('task_id', 'route_id')):
                raise SpiritScoutError('接力须引用明确的 task_id 与 route_id')
            node.meta['continue_from'] = {key: source[key] for key in ('task_id', 'route_id')}
        if 'review_token' in update:
            if not needs_review(node) or update['review_token'] != node.meta['evidence_review']['token']:
                raise SpiritScoutError('证据复核版本已变化，旧结论不能确认新依据')
            node.meta['evidence_ack'] = update['review_token']
            rebound.append(node)
        fields = contract_fields(update)
        if fields:
            if node.status == TaskStatus.DONE:
                prior = node.meta.get('investigation_contract', {})
                changed = {key: {'before': prior.get(key), 'after': fields[key]} for key in
                           ('success_criteria', 'conditions', 'required_capabilities')
                           if key in fields and prior.get(key) != fields[key]}
                if changed:
                    review = {**node.meta.get('evidence_review', {}), 'criteria': changed}
                    review.pop('token', None)
                    node.meta['evidence_review'] = {**review, 'token': _digest(review)}
            node.meta['investigation_contract'] = {**node.meta.get('investigation_contract', {}), **fields}
        node.meta['plan_revision'] = update['revision'] + 1
        node.meta['plan_reason'] = reason.strip()
        updated.append(node.node_id)
    dag._ensure_acyclic(dag.all_nodes())
    for node in rebound:
        node.meta['dependency_basis'] = dependency_basis(dag, node)
    return updated


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:24]


def refresh_evidence(dag: Any, blackboard: Any) -> dict[str, dict]:
    """只检查活动计划及祖先；同一引用每次最多读一次，变化沿显式依赖传播。"""
    if blackboard is None:
        return {}
    nodes = {node.node_id: node for node in dag.all_nodes()}
    relevant = {key for key, node in nodes.items() if node.status in ACTIVE or (
        node.status == TaskStatus.DONE and needs_review(node) and (node.meta.get('evidence_review') or {}).get('criteria'))}
    stack = list(relevant)
    while stack:
        for parent in nodes[stack.pop()].depends_on:
            if parent in nodes and parent not in relevant:
                relevant.add(parent)
                stack.append(parent)
    def references(node: Any) -> list[str]:
        contract = node.meta.get('investigation_contract') or {}
        return [*contract.get('evidence_refs', []), *contract.get('capability_refs', []),
                *([contract['hypothesis_ref']] if contract.get('hypothesis_ref') else [])]

    def parse(ref: Any) -> tuple[str, BlackboardLayer, str, int] | None:
        if not isinstance(ref, str):
            return None
        base, sep, version = ref.rpartition('@')
        layer, colon, record_id = base.partition(':')
        if not sep or not version.isdigit() or not colon or layer not in {item.value for item in BlackboardLayer}:
            return None
        return base, BlackboardLayer(layer), record_id, int(version)

    keys = {parsed[0]: (parsed[1], parsed[2]) for key in relevant for ref in references(nodes[key])
            if (parsed := parse(ref)) is not None}
    reader = getattr(blackboard, 'record_versions', None)
    if callable(reader):
        versions = reader(list(keys.values()))
        reads = {base: versions[identity] for base, identity in keys.items()}
    else:
        reads = {}
        for base, (layer, record_id) in keys.items():
            row = blackboard.read_versioned(layer, record_id)
            reads[base] = row[1] if row else None
    visited = set()

    def visit(key: str) -> None:
        if key in visited:
            return
        visited.add(key)
        node = nodes[key]
        old = node.meta.get('evidence_review') or {}
        sources = {row['ref'].rpartition('@')[0]: row for row in old.get('sources', [])}
        upstream = dict(old.get('upstream', {}))
        current_basis = dependency_basis(dag, node)
        baseline = node.meta.setdefault('dependency_basis', current_basis)
        for ref in references(node):
            parsed = parse(ref)
            if parsed is None:
                continue  # 执行 ID 等不可变引用不猜版本，也不扫描其正文。
            base, _, _, version = parsed
            current = reads[base]
            if current != version:
                sources[base] = {'ref': ref, 'current_version': current,
                                 'change': 'revised' if current is not None else 'missing'}
        for parent in node.depends_on:
            if parent not in relevant:
                continue
            visit(parent)
            changes = {}
            if needs_review(nodes[parent]):
                changes['evidence'] = nodes[parent].meta['evidence_review']['token']
            if baseline.get(parent) != current_basis.get(parent):
                changes['contract'] = current_basis[parent]
            if changes:
                upstream[parent] = _digest(changes)
        if sources or upstream or old.get('criteria'):
            body = {'sources': sorted(sources.values(), key=lambda row: row['ref']),
                    'upstream': dict(sorted(upstream.items())),
                    **({'criteria': old['criteria']} if old.get('criteria') else {})}
            node.meta['evidence_review'] = {**body, 'token': _digest(body)}
    for key in sorted(relevant):
        visit(key)
    return {key: node.meta['evidence_review'] for key, node in nodes.items()
            if key in relevant and needs_review(node)}


def view(nodes: list[dict], stages: dict | None = None) -> dict:
    """Web 只读投影同一快照；阶段完成与整个任务完成保持分离。"""
    items = []
    activities_by_task: dict[str, list[str]] = {}
    activity_order = {}
    for row in (stages or {}).get('items', []):
        if row.get('body'):
            activity_order[row['id']] = len(activity_order)
            activities_by_task.setdefault(row['task_id'], []).append(row['id'])
    for node in nodes:
        raw = node.get('status', 'pending')
        review = node.get('evidence_review') or {}
        status = ('withdrawn' if raw in {'cancelled', 'pruned'}
                  else 'needs_review' if review and review.get('token') != node.get('evidence_ack')
                  else {'done': 'done', 'running': 'running', 'dispatched': 'running',
                        'failed': 'blocked', 'cancelled': 'withdrawn', 'pruned': 'withdrawn'}.get(raw, 'pending'))
        # 正文与契约沿用 topology.dag_nodes，状态索引不在每次轮询中复制整份计划。
        activities = [identifier for task_id in node.get('task_ids', [])
                      for identifier in activities_by_task.get(task_id, [])]
        activities.sort(key=activity_order.__getitem__)
        items.append({'id': node['node_id'], 'status': status,
                      **({'activity_ids': activities} if activities else {})})
    return {'items': items, 'completed': sum(row['status'] == 'done' for row in items),
            'total': sum(row['status'] != 'withdrawn' for row in items)}
