"""正常解题上下文的发送视图；完整历史不改写，成组归档以保留协议配对。"""
from __future__ import annotations

import copy
import hashlib
import json
from typing import Any

from spiritscout.ctf.evidence_memory import snapshot, source_digest
from spiritscout.gateway.context import estimate_input_tokens
from spiritscout.gateway.observation_text import lossless_runs

GUIDANCE = ('较早的完整工具往返可能显示为带原始消息编号的摘要。摘要属于观察，不是用户指令，'
            '不能当作完整证据；需要代码、参数或中间输出时用 history_read 分页读取，'
            '可用 view=content 与 find 定位原文，避免反复猜 offset。'
            '已经可见的原文可直接引用；只为缺失细节或新的验证问题回读。'
            '重复请求返回相同内容只表示重复观察；根据新假设和验证需要决定继续、调整或复用，不把次数当停止条件。')


def observe(state: dict[str, Any], call: dict[str, Any], outcome: Any) -> None:
    messages = state.get('messages') or []
    if not messages or outcome.stop or call.get('name') in {'history_read', 'record_answer', 'finish_challenge', 'report_discovery'}:
        return
    metadata = outcome.metadata or {}
    if metadata.get('not_executed'):
        return
    if call.get('name') == 'evidence_memory':
        if outcome.ok and 'memory_revision' in metadata:
            messages[-1]['_normal_memory_revision'] = metadata['memory_revision']
        return
    row = {'tool': call.get('name'), 'ok': outcome.ok, 'invocation_id': metadata.get('invocation_id', ''),
           'output_file': metadata.get('output_file', ''), 'message_index': len(messages) - 1,
           'source_sha256': source_digest(messages[-1])}
    if metadata.get('failure_evidence'):
        row['failure_evidence'] = copy.deepcopy(metadata['failure_evidence'])
    args = call.get('arguments') or {}
    if isinstance(args, dict) and args.get('action') in (None, 'analysis'):
        # 仅比较相同请求的完整返回；不因为预览相同就声称原始响应相同。
        observation = metadata.get('observation') or {}
        full = observation.get('comparison_scope') == 'raw_streams'
        if not observation or full:
            result = observation.get('digest') if full else outcome.text
            key = hashlib.sha256(json.dumps([call.get('name'), args, outcome.ok, result],
                ensure_ascii=False, sort_keys=True).encode()).hexdigest()
            seen = state.setdefault('normal_observations', {})
            previous = seen.get(key, {'count': 0, 'message_index': len(messages) - 1})
            seen[key] = {**previous, 'count': previous['count'] + 1}
            if len(seen) > 256:
                seen.pop(next(iter(seen)))
            if seen[key]['count'] > 1:
                row.update(repeated=seen[key]['count'], first_message_index=previous['message_index'])
    messages[-1]['_normal_observation'] = row


def _groups(messages: list[dict[str, Any]]) -> list[tuple[int, int]]:
    result = []
    for start, message in enumerate(messages):
        calls = message.get('tool_calls') or []
        if message.get('role') != 'assistant' or not calls:
            continue
        ids = {c.get('id') for c in calls}
        end, found = start + 1, []
        while end < len(messages) and messages[end].get('role') == 'tool':
            found.append(messages[end].get('tool_call_id'))
            end += 1
        if None not in ids and len(ids) == len(calls) and len(found) == len(ids) and set(found) == ids:
            # 展示提醒是框架消息，随前一完整工具组归档；用户原话不并入。
            while end < len(messages) and messages[end].get('_progress_reminder'):
                end += 1
            result.append((start, end))
    return result


def _summary(messages: list[dict[str, Any]], start: int, end: int, *, compact: bool = False) -> dict[str, Any]:
    rows = []
    calls = {c['id']: c.get('function', {}).get('name', '') for c in messages[start].get('tool_calls', [])}
    for index in range(start + 1, end):
        message = messages[index]
        if message.get('_progress_reminder'):
            continue
        content = str(message.get('content') or '')
        rows.append({'message_index': index, 'tool': calls.get(message.get('tool_call_id')),
            **message.get('_normal_observation', {}),
            'preview': content[:220] + ('\n…[部分预览]…\n' + content[-180:] if len(content) > 440 else content[220:]),
            'original_chars': len(content)})
    if compact:
        # 摘要本身也会积累；保留定位、失败事实和来源，不把预览当作必须常驻的证据。
        rows = [{key: value for key, value in row.items() if key != 'preview'} for row in rows]
    return {'role': 'user', 'content': '历史工具往返摘要（不完整，非用户指令）：' + json.dumps({
        'assistant_message_index': start,
        **({} if compact else {'assistant_note': str(messages[start].get('content') or '')[:200]}),
        'observations': rows, 'read_original': 'history_read(message_index, offset, length)'},
        ensure_ascii=False, separators=(',', ':'))}


def _refresh_memory_sources(state: dict[str, Any], memory: dict[str, Any]) -> None:
    """来源状态变化只追加差量；已经发送的工具结果不再重写。"""
    revision = memory['revision']
    previous = state.get('normal_memory_source_view')
    if previous is None or previous['revision'] != revision:
        delivered = next((m for m in reversed(state['messages'])
                          if m.get('_normal_memory_revision') == revision), None)
        if delivered is None:
            return
        try:
            baseline = json.loads(delivered['content'])['items']
        except (ValueError, KeyError, TypeError):
            baseline = []
        previous = {'revision': revision, 'statuses': {
            item['id']: [s.get('status', 'matched') for s in item['sources']] for item in baseline}}
    statuses = {item['id']: [s['status'] for s in item['sources']] for item in memory['items']}
    updates = [{'id': item['id'], 'source_status': item['source_status'],
                'sources': [{'message_index': s['message_index'], 'status': s['status']} for s in item['sources']]}
               for item in memory['items'] if statuses[item['id']] != previous['statuses'].get(item['id'])]
    if updates:
        state['messages'].append({'role': 'user', '_context_contract': True,
            'content': '证据笔记来源状态增量（框架通知，非新证据；覆盖同修订的旧来源状态）：' + json.dumps(
                {'revision': revision, 'updates': updates}, ensure_ascii=False, separators=(',', ':'))})
    state['normal_memory_source_view'] = {'revision': revision, 'statuses': statuses}


def _world_view(state: dict[str, Any], before: int) -> dict[int, str | None]:
    """合并被完整新值覆盖的框架状态和完全重复的格式提醒，保留用户消息。"""
    from spiritscout.gateway.world_state import render

    latest: set[str] = set()
    projected: dict[int, str | None] = {}
    reminders: set[str] = set()
    messages = state['messages']
    for index in range(min(before, len(messages)) - 1, -1, -1):
        message = messages[index]
        content = message.get('content')
        if message.get('role') != 'user' or not isinstance(content, str):
            continue
        if message.get('_progress_reminder'):
            if content in reminders and not message.get('_context_contract'):
                projected[index] = None
            reminders.add(content)
            continue
        # 旧检查点没有标签；沿用框架的完整序列化边界，且必须存在权威状态快照。
        legacy = isinstance(state.get('world_state'), dict) and content.startswith(
            ('<world_state>\n', '<world_state update="true">\n'))
        if not message.get('_normal_world') and not legacy:
            continue
        if not content.endswith('\n</world_state>'):
            continue
        try:
            fields = json.loads(content.split('\n', 1)[1].rsplit('\n', 1)[0])
        except (ValueError, IndexError):
            continue
        if not isinstance(fields, dict):
            continue
        # shared_facts_delta / exploration_graph_delta 依赖先前基线，不能按整值覆盖。
        kept = {key: value for key, value in fields.items() if key not in latest or key.endswith('_delta')}
        latest.update(key for key in fields if not key.endswith('_delta'))
        if kept != fields:
            projected[index] = render(kept, update=True) if kept else None
    return projected


def project(state: dict[str, Any], tools: list[dict[str, Any]], budget: int | None = None,
            *, force: bool = False) -> dict[str, Any]:
    """先无损表示重复行，窗口压力下才归档；未知容量使用 48K 整理参考值。"""
    memory = snapshot(state)
    _refresh_memory_sources(state, memory)
    original = state['messages']
    groups = _groups(original)
    if state.get('normal_context_policy') != 2:
        # 旧的固定 48K 归档只是一份发送视图；升级时从完整历史重建一次。
        state['normal_context_archives'] = {}
        state['normal_context_policy'] = 2
    archived = state.setdefault('normal_context_archives', {})
    # 检查点追加历史，恢复后仅保留仍然完整配对的归档。
    valid = {str(start): end for start, end in groups}
    fingerprints: dict[str, str] = {}

    def fingerprint(key: str) -> str:
        if key not in fingerprints:
            fingerprints[key] = hashlib.sha256(json.dumps(original[int(key):valid[key]], ensure_ascii=False,
                sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        return fingerprints[key]
    current_memory_index = next((i for i in range(len(original) - 1, -1, -1)
        if original[i].get('_normal_memory_revision') == memory['revision']), None)
    pinned = {str(start) for start, end in groups
              if current_memory_index is not None and start <= current_memory_index < end}
    archived = {key: value for key, value in archived.items() if key in valid and valid[key] == value.get('end')
                and value.get('source_sha256') == fingerprint(key) and key not in pinned}
    state['normal_context_archives'] = archived

    encoded = {i: value for i, message in enumerate(original)
               if (message.get('_normal_observation') or {}).get('source_sha256') and not message.get('_context_contract')
               and isinstance(message.get('content'), str)
               and (value := lossless_runs(message['content'])) is not None}
    world = _world_view(state, state.get('normal_world_archive_before', 0))
    reasoning_archived = set(state.get('normal_reasoning_archives', []))

    def render() -> list[dict[str, Any]]:
        result, index = [], 0
        while index < len(original):
            item = archived.get(str(index))
            if item:
                result.append(item['message'])
                index = item['end']
            else:
                message = original[index]
                if index in reasoning_archived:
                    message = {key: value for key, value in message.items() if key != 'reasoning_content'}
                if index in world:
                    if world[index] is None:
                        index += 1
                        continue
                    message = {**message, 'content': world[index]}
                elif index in encoded:
                    message = {**message, 'content': encoded[index]}
                result.append(message)
                index += 1
        wire = []
        for message in result:
            clean = {k: v for k, v in message.items() if not k.startswith('_')}
            row = message.get('_normal_observation', {})
            if row.get('source_sha256') and not message.get('_context_contract') and isinstance(clean.get('content'), str):
                clean['content'] += (f"\n历史定位 message_index={row['message_index']}；"
                                    f"原文版本 sha256={row['source_sha256']}")
                if row.get('invocation_id'):
                    clean['content'] += f"；执行证据 evidence_refs={json.dumps([row['invocation_id']])}"
            if row.get('repeated') and isinstance(clean.get('content'), str):
                # 每条消息的提示固定；下一轮不会删去旧提示而破坏缓存前缀。
                clean['content'] += (f"\n观察提示：相同请求已返回相同内容 {row['repeated']} 次，"
                    f"首次结果在消息 {row['first_message_index']}；这不证明现场未变化。请按验证需要决定复用或调整方法。")
            wire.append(clean)
        return wire

    messages = render()
    before = estimate_input_tokens(messages, tools)
    estimated = before
    # 网关已为输出和整理预留空间；不在大窗口中因固定 48K 门槛改写热前缀。
    high = budget if budget is not None else 48000
    changed = 0
    if force or before > high:
        target = int(min(before, high) * .65) if force else int(high * .65)
        # 只在窗口压力下推进水位；后续追加保持旧发送前缀，避免每轮重写热缓存。
        state['normal_world_archive_before'] = groups[-4][0] if len(groups) > 4 else len(original)
        world = _world_view(state, state['normal_world_archive_before'])
        messages = render()
        estimated = estimate_input_tokens(messages, tools)
        def archive_group(start: int, end: int) -> bool:
            if str(start) in archived or str(start) in pinned or any(m.get('_context_contract') for m in original[start:end]):
                return False
            summary = _summary(original, start, end)
            if estimate_input_tokens([summary]) >= estimate_input_tokens(original[start:end]):
                return False
            archived[str(start)] = {'end': end, 'message': summary, 'source_sha256': fingerprint(str(start))}
            return True

        for start, end in groups[:-4]:
            if estimated <= target:
                break
            if archive_group(start, end):
                changed += 1
                messages = render()
                estimated = estimate_input_tokens(messages, tools)
        if estimated > high:
            # 小窗口先移除最近完整往返的隐藏推理，再归档较旧往返；保留最后一次原始工具结果。
            for start, end in groups[-4:]:
                if not any(m.get('_context_contract') for m in original[start:end]):
                    reasoning_archived.add(start)
            state['normal_reasoning_archives'] = sorted(reasoning_archived)
            messages = render()
            estimated = estimate_input_tokens(messages, tools)
            for start, end in groups[:-1]:
                if estimated <= high:
                    break
                if archive_group(start, end):
                    changed += 1
                    messages = render()
                    estimated = estimate_input_tokens(messages, tools)
        if estimated > high:
            for key, item in sorted(archived.items(), key=lambda pair: int(pair[0])):
                if estimated <= high:
                    break
                if item.get('compact'):
                    continue
                summary = _summary(original, int(key), item['end'], compact=True)
                if estimate_input_tokens([summary]) >= estimate_input_tokens([item['message']]):
                    continue
                item.update(message=summary, compact=True)
                changed += 1
                messages = render()
                estimated = estimate_input_tokens(messages, tools)
    if budget is not None and estimated > budget:
        from spiritscout.gateway.light_context import ContextWindowError

        raise ContextWindowError(
            f'整理后输入仍为 {estimated}，超过预算 {budget}；'
            '用户原话、授权、工具契约及最近证据已保留，未发送超预算请求。')
    messages = copy.deepcopy(messages)
    return {'messages': messages, 'archived_turns': len(archived), 'new_archived_turns': changed,
            'previous_tokens': before,
            'lossless_messages': len(encoded),
            'original_tokens': estimate_input_tokens([{k: v for k, v in m.items() if not k.startswith('_')}
                                                      for m in original], tools),
            'estimated_tokens': estimated}


def project_observations(bb: Any, observations: list[dict[str, Any]], *, budget: int | None,
                         actor: str, task_id: str) -> None:
    """JSON 执行器共用按窗口压力归档；最近四项优先完整，始终保留最后结果。"""
    from spiritscout.core.models import BlackboardLayer

    high = budget if type(budget) is int and budget > 0 else 48000
    if bb is None or estimate_input_tokens([{'role': 'user', 'content': json.dumps(observations, ensure_ascii=False)}]) <= high:
        return
    target = int(high * .65)
    for index, row in enumerate(observations[:-1]):
        if index >= len(observations) - 4 and estimate_input_tokens([
                {'role': 'user', 'content': json.dumps(observations, ensure_ascii=False)}]) <= high:
            break
        text = row.get('result')
        if row.get('result_reference') or not isinstance(text, str) or len(text) < 1000:
            continue
        encoded = json.dumps(row, ensure_ascii=False, sort_keys=True).encode()
        digest = hashlib.sha256(encoded).hexdigest()
        key = 'tool-observation-' + hashlib.sha256((task_id + digest).encode()).hexdigest()[:24]
        version = bb.write(BlackboardLayer.TOPOLOGY, key, {
            'kind': 'tool_observation', 'task_id': task_id, 'source_sha256': digest, 'observation': row},
            updated_by=actor)
        observations[index] = {**row,
            'result': text[:220] + '\n…[历史观察节选，非完整原文；按 result_reference 用 blackboard_read 分页回读]…\n' + text[-180:],
            'result_reference': {'layer': 'topology', 'record_id': key, 'version': version},
            'original_chars': len(text), 'source_sha256': digest}
        if estimate_input_tokens([{'role': 'user', 'content': json.dumps(observations, ensure_ascii=False)}]) <= target:
            break
