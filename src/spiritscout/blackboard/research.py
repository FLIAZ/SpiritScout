"""探索图中的目标机制模型；结构与引用由运行时检查，技术判断由模型维护。"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from spiritscout.core.models import BlackboardLayer

GUIDANCE = (
    '围绕目标建立够用的机制模型：谁拥有目标能力、自己可控什么、经过何种处理、'
    '跨越哪条信任边界、已有能力的依据以及还缺哪一环。正常功能走访服务于当前未知，不作完整走访的前置验收。'
    '优先验证可控内容与特权主体、解释器、敏感对象或状态交接的连接处；从目标倒推条件，同时从已有证据正推能力。'
    '核对多组件解释差异、检查与使用的时序，以及结果能否被观察；特殊实现是线索，不是结论。'
    '比较候选实验能补哪个缺口、区分哪些解释，以及模型往返、执行、等待和恢复的总成本。'
    '失败先区分实现失败、测量未定、尚未覆盖与有效反证，结论只覆盖实际条件和假设层级。'
    '关键排除在现有 criteria.conditions、alternatives 和 evidence_refs 中保留实测范围、未覆盖解释与依据；普通探索无需额外登记。'
    '本地利用已验证时，用现有 attempt.criteria.conditions 保留实际二进制/运行库、启动条件、'
    '利用脚本与验证结果的来源，mechanism.capability_refs 引用这些依据；已验证原语不因远程失败被整体抹去。'
    '需要去赛题远程容器拿答案时，复用利用并核对首个未成立的条件；远程尝试另记条件、实测结果和剩余缺口。'
    '二进制或 libc/loader、地址/偏移、保护与运行限制、交互同步和连接方式、结果读取等只是按证据选择的差异方向，'
    '不是固定步骤；一次只改变与当前失败有关的条件。调试器下成功、自生成配置、版本号相同均不足以证明远程等价。'
    '远程 EOF、崩溃、连接失败、无输出或假设未成立分别判断；保留本地成功基线，继续校准而非反复重跑或从头枚举。'
    '重建实例仅改变证据适用条件，不抹去已发现能力；复验前保留为历史依据，不当作当前事实。'
    '机制变化时复用 goal 节点的 mechanism 更新；capability_refs 指向已有依据，仍须核对条件，引用不等于已证明。'
    '也可随已有 exploration JSON 附 mechanism，无需为记录模型额外调用工具或等待主控。未知保持空缺，不强制填表。'
    'mechanism 可含 objective:str 与 privileged_subjects、controlled_inputs、transformations、trust_boundaries、'
    'required_capabilities、capability_refs、remaining_unknowns:[str]。'
)
LIST_FIELDS = ('privileged_subjects', 'controlled_inputs', 'transformations', 'trust_boundaries',
               'required_capabilities', 'capability_refs', 'remaining_unknowns')
SCHEMA = {'type': 'object', 'additionalProperties': False, 'properties': {
    'objective': {'type': 'string', 'maxLength': 600},
    **{key: {'type': 'array', 'maxItems': 12, 'items': {'type': 'string', 'maxLength': 300}}
       for key in LIST_FIELDS}}}


def normalize(value: Any) -> dict:
    if not isinstance(value, dict) or set(value) - {'objective', *LIST_FIELDS}:
        raise ValueError('mechanism 须为目标机制对象，不能含未知字段')
    result = {}
    if 'objective' in value:
        if not isinstance(value['objective'], str) or len(value['objective']) > 600:
            raise ValueError('mechanism.objective 须为最多 600 字符的文本')
        result['objective'] = value['objective'].strip()
    for key in LIST_FIELDS:
        if key not in value:
            continue
        items = value[key]
        if (not isinstance(items, list) or len(items) > 12
                or any(not isinstance(item, str) or not item.strip() or len(item) > 300 for item in items)):
            raise ValueError(f'mechanism.{key} 须为最多 12 项非空短文本')
        result[key] = list(dict.fromkeys(item.strip() for item in items))
    return result


def ensure_contract(state: dict, bb: Any = None) -> None:
    """恢复中的旧会话追加一次新契约；不重写已缓存的消息前缀。"""
    messages = state.setdefault('messages', [])
    if not state.get('research_contract_v3') and not any(GUIDANCE in str(message.get('content', '')) for message in messages):
        messages.append({'role': 'user', 'content': GUIDANCE, '_context_contract': True})
    state['research_contract_v3'] = True
    key = state.get('research_model_ref')
    row = bb.read_versioned(BlackboardLayer.TOPOLOGY, key) if bb is not None and key else None
    if row:
        view = {
            'research_model': row[0].get('mechanism', {}),
            'blackboard_ref': {'layer': 'topology', 'record_id': key, 'version': row[1]},
            'capability_basis': capability_basis(bb, row[0].get('mechanism') or {}),
            'assessment': 'model_reported',
            **({'origin': state['research_model_origin'],
                'notice': '继承的机制及能力是历史声明，须按当前目标复核适用条件；拒收旧对话不等于推翻旧发现。'}
               if state.get('research_model_origin') else {})}
        encoded = json.dumps(view, ensure_ascii=False, sort_keys=True)
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        if state.get('research_basis_seen') == digest:
            return
        messages.append({'role': 'user', '_context_contract': True, 'content': encoded})
        state['research_model_seen'] = row[1]
        state['research_basis_seen'] = digest


def capability_basis(bb: Any, model: dict) -> list[dict]:
    """回读已有能力引用的当前条件与结果；不把本地成功升级为远程成功。"""
    from spiritscout.blackboard.provenance import resolve_source

    result = []
    with bb.transaction() as conn:
        for ref in model.get('capability_refs', [])[:12]:
            source = resolve_source(conn, ref)
            item = {'ref': ref, 'source': source, 'assessment': 'unverified'}
            if source.get('kind') == 'blackboard':
                row = conn.execute('SELECT version,data FROM bb_records WHERE layer=? AND record_id=?',
                                   (source['layer'], source['record_id'])).fetchone()
                if row:
                    data = json.loads(row['data'])
                    observation = {key: data[key] for key in ('text', 'state', 'reason', 'criteria', 'evidence_refs',
                        'public_evidence_refs') if key in data}
                    encoded = json.dumps(observation, ensure_ascii=False)
                    if len(encoded) > 1800:
                        observation = {'state': data.get('state'), 'partial': True,
                            'preview': encoded[:1200] + '\n…[部分预览，按当前引用读取完整条件]…\n' + encoded[-400:],
                            'read_ref': f'{source["layer"]}:{source["record_id"]}@{row["version"]}'}
                    item.update(current_version=row['version'], basis_changed=row['version'] != source['version'],
                                observation=observation)
            result.append(item)
    return result


def snapshot(bb: Any) -> dict:
    """独立的小目录避免目标模型被大量新尝试挤出；原文与版本仍在探索图。"""
    rows = bb.query(BlackboardLayer.TOPOLOGY, data_filter=('research_model', 'v1'), limit=9)
    references = {}
    for row in rows[:8]:
        for ref in (row['data'].get('mechanism') or {}).get('capability_refs', []):
            base, sep, version = ref.rpartition('@')
            layer, colon, key = base.partition(':')
            if sep and version.isdigit() and colon and key and layer in {item.value for item in BlackboardLayer}:
                references[ref] = ((BlackboardLayer(layer), key), int(version))
    versions = bb.record_versions([item[0] for item in references.values()]) if references else {}
    items = []
    for row in rows[:8]:
        data = row['data']
        model = data.get('mechanism') or {}
        items.append({'blackboard_ref': {'layer': 'topology', 'record_id': row['record_id'], 'version': row['version']},
                      'task_id': data.get('task_id', ''), 'state': data.get('state'),
                      'objective': model.get('objective', data.get('text', '')),
                      'remaining_unknowns': model.get('remaining_unknowns', []),
                      'capability_refs': model.get('capability_refs', []),
                      'capability_basis': capability_basis(bb, model),
                      'basis_changes': [{'ref': ref, 'current_version': versions[references[ref][0]]}
                                        for ref in model.get('capability_refs', []) if ref in references
                                        and versions[references[ref][0]] != references[ref][1]],
                      'assessment': 'model_reported'})
    items.sort(key=lambda item: item['blackboard_ref']['record_id'])
    return {'items': items, 'partial': len(rows) > 8,
            'notice': '目标机制目录，非独立验证结论；处理链、边界和条件按引用读取。窗口退出不表示模型撤回。'}


def critical_claims(bb: Any, task_ids: list[str]) -> list[dict]:
    """当前任务的关键排除投影；不根据正文猜测、更不把声明变成事实。"""
    if bb is None:
        return []
    rows = bb.query(BlackboardLayer.TOPOLOGY, limit=10000, data_filter=('kind', 'exploration'))
    claims = []
    for row in rows:
        data = row['data']
        if data.get('task_id') not in task_ids or data.get('node_type') != 'attempt' or data.get('state') not in {'refuted', 'exhausted', 'blocked'}:
            continue
        criteria = data.get('criteria') if isinstance(data.get('criteria'), dict) else {}
        def preview(text):
            if not isinstance(text, str):
                return ''
            return text if len(text) <= 600 else text[:400] + '\n…[部分预览，请按 claim_ref 读全文]…\n' + text[-160:]

        claims.append({'claim_ref': f"topology:{row['record_id']}@{row['version']}",
                       'task_id': data['task_id'], 'claim': data.get('text', ''),
                       'conditions': preview(criteria.get('conditions', '')), 'alternatives': preview(criteria.get('alternatives', '')),
                       'partial': any(isinstance(criteria.get(key), str) and len(criteria[key]) > 600
                                      for key in ('conditions', 'alternatives')),
                       'validity': criteria.get('validity', 'unknown'), 'outcome': criteria.get('outcome', 'inconclusive'),
                       'evidence_refs': list(dict.fromkeys(ref for field in ('evidence_refs', 'public_evidence_refs')
                           for ref in (data.get(field) if isinstance(data.get(field), list) else [])
                           if isinstance(ref, str)))[:8],
                       'assessment': 'model_reported',
                       'question': '判断是否超出实际覆盖范围；核对相反观察及未覆盖解释'})
    return claims[:12]
