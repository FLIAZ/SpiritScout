"""WriteUp 的读者材料；内部追溯记录保留在会话，不拼入成品。"""
from __future__ import annotations

import copy
from typing import Any

from spiritscout.ctf.report_evidence import technical_appendix


def reader_digest(digest: dict[str, Any]) -> dict[str, Any]:
    """原始证据不变；写手只获得技术材料，短编号仅供核对。"""
    data = copy.deepcopy(digest)
    local = 'local_answer_completion' in data
    completions = data.get('local_answer_completion') or {}
    challenges = []
    for challenge in data.get('challenges', []):
        completion = completions.get(str(challenge.get('id') or ''), {})
        if not local:
            challenges.append(challenge)
            continue
        challenges.append({
            **{k: v for k, v in challenge.items() if k != 'id'},
            '答案记录状态': ('已在本地记录完成；需根据下方实际证据说明验证程度，无平台判定'
                           if completion.get('completed') is True else '尚未在本地确认完成，无平台判定'),
        })
    technical = data.get('technical_evidence') or {}
    evidence_ids = {row.get('invocation_id'): f'E{index}'
                    for index, row in enumerate(technical.get('executions', []), 1)}
    for index, row in enumerate(technical.get('executions', []), 1):
        row['source_ref'] = f'E{index}'
        for key in ('invocation_id', 'task_id', 'route_id', 'workdir', 'output_file'):
            row.pop(key, None)
    for index, row in enumerate(technical.get('source_files', []), 1):
        row['source_ref'] = f'S{index}'
    for index, row in enumerate(technical.get('analysis_notes', []), 1):
        row['source_ref'] = f'N{index}'
        row.pop('path', None)
    return {
        'challenges': challenges,
        'answers': [{'value': f.get('value', ''),
            **({'challenge_id': f.get('challenge_id', ''), '平台判定': (
                '正确' if f.get('accepted') is True else '错误' if f.get('accepted') is False else '无判定')}
               if not local else {}),
            '解答审查（草稿，以实际证据为准）': {
                k: v for k, v in (f.get('answer_review') or {}).items() if not k.endswith('evidence_refs')},
            '验证证据': [evidence_ids[ref] for ref in ((f.get('answer_review') or {}).get('validation_evidence_refs')
                        or f.get('evidence_refs', [])) if ref in evidence_ids]}
            for f in data.get('flags', [])],
        'working_notes': {
            '说明': '执行中的草稿与观察，仅作线索；不能当作已验证事实，也不要照抄系统状态或编排过程。',
            '观察': [task for task in data.get('routes_notes', []) if isinstance(task, str)] + [
                     n for task in data.get('routes_notes', []) if isinstance(task, dict)
                     for route in task.get('routes', []) if isinstance(route, dict)
                     for n in route.get('notes', [])],
            '发现': [f.get('text', '') for f in data.get('findings', [])],
            '过程摘录': [r.get('text', '') for r in data.get('chronology', [])],
        },
        'technical_evidence': technical,
    }


def fallback_writeup(digest: dict[str, Any]) -> str:
    """未生成叙述时只提供可核对的材料，不把 Agent 草稿包装成完整解题过程。"""
    answers = '\n'.join('- `' + str(row.get('value', '')) + '`' for row in digest.get('flags', []))
    return ('# 解题记录（待整理）\n\n解题正文未生成。以下保留答案记录与实际技术证据，'
            '不据此推断答案已验证或平台已判对。\n\n## 答案记录\n\n'
            + (answers or '未记录答案。') + technical_appendix(digest))
