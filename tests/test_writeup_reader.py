"""单题报告正文材料去除编排字段，技术原文与追溯映射保持完整。"""
from __future__ import annotations

import copy
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from spiritscout.ctf.writeup import _writer_material, writeup_body
from spiritscout.ctf.writeup_style import fallback_writeup


class WriteupReaderTests(unittest.IsolatedAsyncioTestCase):
    def digest(self):
        return {'challenges': [{'id': 'mission-1', 'title': '流量分析'}],
                'flags': [{'value': 'fixture-answer', 'flag_id': 'flag-private', 'found_by': 'ctf_misc',
                           'challenge_id': 'mission-1', 'submitted': False, 'accepted': None}],
                'local_answer_completion': {'mission-1': {'completed': True, 'answer_ids': ['flag-private']}},
                'rounds': 4, 'dag': [{'title': 'internal-node'}],
                'routes_notes': [{'task_id': 'task-private', 'agent': 'ctf_misc',
                                  'routes': [{'name': 'route-private', 'notes': ['观察到查询参数分段']}]}],
                'chronology': [{'text': 'record_answer 由执行器返回 completed=true'}],
                'technical_evidence': {'executions': [{'invocation_id': 'inv-private', 'task_id': 'task-private',
                    'route_id': 'route-private', 'workdir': '/private/session', 'returncode': 0,
                    'parameters': {'command': "python -c 'completed = 1; print(completed)'"},
                    'stdout': '1', 'output_file': '/private/session/output.log'}],
                    'source_files': [{'path': 'attachments/solve.py', 'start_line': 1, 'excerpt': False,
                                      'content': 'def accepted(value):\n    return value\n'}]}}

    async def test_reader_projection_preserves_evidence_without_private_index(self):
        digest = self.digest()
        original = copy.deepcopy(digest)
        material = json.loads(_writer_material(digest))
        for key in ('local_answer_completion', 'dag', 'rounds', 'routes_notes', 'flags'):
            self.assertNotIn(key, material)
        self.assertNotIn('mission-1', json.dumps(material))
        self.assertNotIn('flag-private', json.dumps(material))
        self.assertNotIn('平台判定', material['answers'][0])
        row = material['technical_evidence']['executions'][0]
        self.assertEqual(row['source_ref'], 'E1')
        self.assertNotIn('invocation_id', row)
        self.assertNotIn('workdir', row)
        self.assertNotIn('output_file', row)
        self.assertEqual(row['parameters'], original['technical_evidence']['executions'][0]['parameters'])
        self.assertEqual(material['technical_evidence']['source_files'][0]['content'],
                         original['technical_evidence']['source_files'][0]['content'])
        gateway = SimpleNamespace(chat=AsyncMock(return_value=SimpleNamespace(
            content='# 流量分析\n\n实际输出：\n```text\n1\n```', finish_reason='stop')))
        body = await writeup_body(gateway, digest=digest)
        self.assertEqual(body, gateway.chat.return_value.content)
        for private in ('证据索引', 'inv-private', '/private/session'):
            self.assertNotIn(private, body)
        self.assertEqual(digest, original)
        self.assertEqual(gateway.chat.await_count, 1, '不为润色额外调用模型')

    async def test_competition_projection_uses_same_clean_material_and_preserves_official_question_id(self):
        digest = self.digest()
        digest.pop('local_answer_completion')
        digest['challenges'][0]['id'] = 'official-42'
        digest['flags'][0].update(challenge_id='official-42', accepted=True, submitted=True)
        original = copy.deepcopy(digest)
        material = json.loads(_writer_material(digest))
        text = json.dumps(material)
        for private in ('task-private', 'route-private', 'inv-private', 'flag-private', '/private/session', 'internal-node'):
            self.assertNotIn(private, text)
        self.assertEqual(material['challenges'][0]['id'], 'official-42')
        self.assertEqual(material['answers'][0]['challenge_id'], 'official-42')
        self.assertEqual(material['answers'][0]['平台判定'], '正确')
        self.assertEqual(material['technical_evidence']['executions'][0]['stdout'], '1')
        self.assertEqual(digest, original)

    async def test_answer_review_and_analysis_notes_remain_drafts_linked_to_real_evidence(self):
        digest = self.digest()
        digest['flags'][0].update(evidence_refs=['inv-private', 'inv-missing'], answer_review={
            'derivation': '依据数据推导答案', 'validation': '该调用输出为 1',
            'validation_evidence_refs': ['inv-private']})
        digest['technical_evidence']['analysis_notes'] = [
            {'path': 'artifacts/analysis.md', 'content': '解题链草稿', 'excerpt': False}]
        original = copy.deepcopy(digest)
        material = json.loads(_writer_material(digest))
        answer = material['answers'][0]
        self.assertEqual(answer['验证证据'], ['E1'], '缺失证据不能生成虚假的编号')
        self.assertEqual(answer['解答审查（草稿，以实际证据为准）']['derivation'], '依据数据推导答案')
        self.assertNotIn('validation_evidence_refs', answer['解答审查（草稿，以实际证据为准）'])
        self.assertEqual(material['technical_evidence']['analysis_notes'][0]['source_ref'], 'N1')
        self.assertNotIn('artifacts/analysis.md', json.dumps(material))
        self.assertEqual(digest, original)

    async def test_validation_references_take_precedence_over_discovery_references(self):
        digest = self.digest()
        digest['flags'][0].update(evidence_refs=['inv-private'], answer_review={
            'validation_evidence_refs': ['inv-validation', 'inv-missing']})
        execution = digest['technical_evidence']['executions'][0]
        digest['technical_evidence']['executions'].append({
            **execution, 'invocation_id': 'inv-validation', 'stdout': 'validation result'})
        original = copy.deepcopy(digest)
        material = json.loads(_writer_material(digest))
        self.assertEqual(material['answers'][0]['验证证据'], ['E2'])
        self.assertEqual(digest, original)

    async def test_private_paths_require_rewrite_while_target_paths_are_preserved(self):
        digest = self.digest()
        private = SimpleNamespace(content='# 复现\n\n请读取 /private/session/output.log。', finish_reason='stop')
        clean = SimpleNamespace(content='# 复现\n\n执行 `cat /answers/flag` 并核对响应。', finish_reason='stop')
        requests = []
        async def respond(messages, **kwargs):
            requests.append(copy.deepcopy(messages))
            return private if len(requests) == 1 else clean
        gateway = SimpleNamespace(chat=AsyncMock(side_effect=respond))
        body = await writeup_body(gateway, digest=digest)
        self.assertEqual(body, clean.content)
        self.assertEqual(gateway.chat.await_count, 2)
        self.assertEqual(requests[0], requests[1][:-1], '重写保留原材料前缀')
        gateway.chat = AsyncMock(return_value=private)
        self.assertIsNone(await writeup_body(gateway, digest=digest))
        self.assertEqual(gateway.chat.await_count, 2, '不会无限润色或把不合格成品当成功')

    async def test_fallback_does_not_present_module_notes_as_solution(self):
        body = fallback_writeup(self.digest())
        prose = body.split('## 技术证据与源码附录')[0]
        self.assertIn('待整理', prose)
        self.assertNotIn('record_answer', prose)
        self.assertNotIn('completed=true', prose)
        self.assertIn('实际标准输出', body)
        self.assertIn('def accepted', body, '保留题目中的同名变量与函数')

    async def test_empty_completion_is_still_single_question_and_not_success(self):
        digest = self.digest()
        digest['local_answer_completion'] = {}
        material = json.loads(_writer_material(digest))
        self.assertIn('尚未', material['challenges'][0]['答案记录状态'])
        self.assertNotIn('rounds', material)

    async def test_short_evidence_ids_survive_whole_item_budget_trimming(self):
        digest = self.digest()
        item = digest['technical_evidence']['executions'][0]
        digest['technical_evidence']['executions'] = [
            {**item, 'invocation_id': f'inv-{i}', 'stdout': 'x' * 12000} for i in range(8)]
        rows = json.loads(_writer_material(digest))['technical_evidence']['executions']
        self.assertLess(len(rows), 8)
        self.assertEqual(rows[-1]['source_ref'], 'E8')
        self.assertEqual(len(rows[-1]['stdout']), 12000)
