from __future__ import annotations

import copy
import json
import unittest
from types import SimpleNamespace

from spiritscout.gateway.normal_context import observe, project


def history(count=10):
    messages = [{'role': 'system', 'content': 'system contract'}, {'role': 'user', 'content': '用户原话与授权范围'}]
    for i in range(count):
        messages.extend([
            {'role': 'assistant', 'content': '', 'reasoning_content': '推导' * 4000,
             'tool_calls': [{'id': f'c{i}', 'type': 'function', 'function': {'name': 'sandbox_exec', 'arguments': '{"command":"read"}'}}]},
            {'role': 'tool', 'tool_call_id': f'c{i}', 'content': f'执行 {i}\n' + 'raw code/output\n' * 800},
        ])
    return messages


class NormalContextTests(unittest.TestCase):
    def test_world_updates_coalesce_under_pressure_and_keep_append_only_prefix(self):
        from spiritscout.gateway.world_state import render

        messages = [{'role': 'system', 'content': 'system'},
                    {'role': 'user', 'content': '用户原话：只做本地分析，不发远程请求。'}]
        for index in range(24):
            messages.extend([
                {'role': 'user', '_normal_world': True, 'content': render({
                    'team': {'state': index, 'notes': 'x' * 3000},
                    'shared_facts_delta': {'upsert': [{'record_id': str(index)}], 'retired': []},
                    'authorization': {'target': 'local', 'revision': index}})},
                {'role': 'assistant', 'content': '', 'tool_calls': [{'id': str(index),
                    'function': {'name': 'read', 'arguments': '{}'}}]},
                {'role': 'tool', 'tool_call_id': str(index), 'content': '实际结果'}])
        original = copy.deepcopy(messages)
        state = {'messages': messages, 'world_state': {'authorization': {'target': 'local'}}}
        first = project(state, [], 10000)
        self.assertLessEqual(first['estimated_tokens'], 10000)
        self.assertEqual(state['messages'], original)
        self.assertIn(original[1], first['messages'])
        fields = {}
        deltas = []
        for message in first['messages']:
            if message.get('content', '').startswith('<world_state'):
                fragment = json.loads(message['content'].split('\n', 1)[1].rsplit('\n', 1)[0])
                fields.update(fragment)
                if 'shared_facts_delta' in fragment:
                    deltas.extend(row['record_id'] for row in fragment['shared_facts_delta']['upsert'])
        self.assertEqual(fields['authorization'], {'target': 'local', 'revision': 23})
        self.assertEqual(fields['team']['state'], 23)
        self.assertEqual(deltas, [str(index) for index in range(24)], '增量不是覆盖值，基线依赖不能丢失')
        messages.append({'role': 'user', '_normal_world': True,
                         'content': render({'team': {'state': 24}}, update=True)})
        second = project(state, [], 10000)
        self.assertEqual(first['messages'], second['messages'][:-1], '未再次触及预算时保留缓存前缀')

    def test_small_window_keeps_latest_raw_result_and_refuses_oversized_user_contract(self):
        from spiritscout.gateway.light_context import ContextWindowError

        original = history()
        state = {'messages': copy.deepcopy(original)}
        view = project(state, [], 16000)
        self.assertLessEqual(view['estimated_tokens'], 16000)
        self.assertIn(original[-1]['content'], view['messages'][-1]['content'])
        self.assertEqual(state['messages'], original)
        protected = [{'role': 'user', 'content': '用户原话' * 20000}]
        with self.assertRaises(ContextWindowError):
            project({'messages': protected}, [], 1000)
        self.assertEqual(protected[0]['content'], '用户原话' * 20000)

    def test_discovery_report_cannot_become_a_new_execution_observation(self):
        state = {'messages': [{'role': 'tool', 'content': '{"ok":true}', 'tool_call_id': 'report'}]}
        before = copy.deepcopy(state)
        observe(state, {'name': 'report_discovery'}, SimpleNamespace(ok=True, stop=False, metadata={}))
        self.assertEqual(state, before)

    def test_failure_facts_and_log_reference_survive_archiving_without_rewriting_history(self):
        messages = history()
        state = {'messages': messages[:4]}
        facts = {'exit_code': -9, 'timed_out': True, 'attribution': 'undetermined'}
        outcome = SimpleNamespace(ok=False, stop=False, text='phase=response_match; pending_ids=[1]',
            metadata={'invocation_id': 'inv-failed', 'output_file': '/fixture/output.log',
                      'failure_evidence': facts})
        observe(state, {'name': 'python', 'arguments': {'code': 'fixture()'}}, outcome)
        state['messages'].extend(messages[4:])
        original = copy.deepcopy(state['messages'])
        result = project(state, [], 16000)
        archived = next(m['content'] for m in result['messages'] if m.get('content', '').startswith('历史工具往返摘要'))
        self.assertIn('inv-failed', archived)
        self.assertIn('/fixture/output.log', archived)
        self.assertIn('undetermined', archived)
        self.assertIn('timed_out', archived)
        self.assertEqual(state['messages'], original)
        self.assertEqual(facts, {'exit_code': -9, 'timed_out': True, 'attribution': 'undetermined'})

    def test_display_reminders_archive_with_tools_without_changing_user_statements(self):
        messages = history()
        for index in range(len(messages) - 1, 1, -2):
            messages.insert(index + 1, {'role': 'user', '_progress_reminder': True,
                                       'content': '公开探索格式提醒' * 100})
        original = copy.deepcopy(messages)
        result = project({'messages': messages}, [], 80000)
        self.assertGreater(result['archived_turns'], 0)
        self.assertEqual(messages, original)
        self.assertIn(original[1], result['messages'])
        reminders = [m for m in result['messages'] if m.get('content') == '公开探索格式提醒' * 100]
        self.assertLess(len(reminders), 10)
        self.assertGreaterEqual(len(reminders), 4)

    def test_archive_preserves_raw_user_contract_and_recent_pairs(self):
        original = history()
        original.insert(8, {'role': 'user', 'content': '新要求，保留所有字节'})
        state = {'messages': copy.deepcopy(original)}
        result = project(state, [], 80000)
        self.assertGreater(result['archived_turns'], 0)
        self.assertLess(result['estimated_tokens'], result['original_tokens'])
        self.assertEqual(state['messages'], original)
        self.assertEqual(result['messages'][-8:], original[-8:])
        self.assertTrue(all(m in result['messages'] for m in original if m['role'] in {'user', 'system'}))
        ids = {c['id'] for m in result['messages'] for c in m.get('tool_calls', [])}
        self.assertEqual(ids, {m['tool_call_id'] for m in result['messages'] if m['role'] == 'tool'})
        self.assertTrue(any('history_read' in str(m['content']) for m in result['messages']))

    def test_incomplete_and_contract_groups_never_archive(self):
        messages = history()
        messages[2]['_context_contract'] = True
        messages[4]['tool_calls'].append({'id': 'missing', 'function': {'name': 'tool'}})
        result = project({'messages': messages}, [], 120000)
        calls = [c['id'] for m in result['messages'] for c in m.get('tool_calls', [])]
        self.assertIn('c0', calls)
        self.assertIn('missing', calls)

    def test_repetition_hint_stays_stable_when_appending_and_raw_is_readable(self):
        state = {'messages': [{'role': 'tool', 'content': 'raw output', 'tool_call_id': 'a'}]}
        call = {'name': 'sandbox_exec', 'arguments': {'command': 'read'}}
        outcome = SimpleNamespace(ok=True, stop=False, text='same', metadata={'observation': {'comparison_scope': 'raw_streams', 'digest': 'same'}})
        observe(state, call, outcome)
        state['messages'].append({'role': 'tool', 'content': 'raw output', 'tool_call_id': 'b'})
        observe(state, call, outcome)
        first = project(state, [])['messages']
        self.assertIn('相同内容 2 次', first[-1]['content'])
        state['messages'].append({'role': 'user', 'content': 'next'})
        second = project(state, [])['messages']
        self.assertEqual(first, second[:-1])
        self.assertEqual(state['messages'][1]['content'], 'raw output')

    def test_identical_truncated_preview_is_not_full_result_equivalence(self):
        state = {'messages': [{'role': 'tool', 'content': 'same preview'}]}
        outcome = SimpleNamespace(ok=True, stop=False, text='same', metadata={'observation': {'comparison_scope': 'display_preview', 'digest': 'same'}})
        for _ in range(3):
            observe(state, {'name': 'sandbox_exec', 'arguments': {'command': 'read'}}, outcome)
        self.assertNotIn('repeated', state['messages'][-1]['_normal_observation'])

    def test_repeated_projection_is_deterministic_and_does_not_alias_history(self):
        state = {'messages': history()}
        first = project(state, [], 16000)
        second = project(state, [], 16000)
        self.assertEqual(first['messages'], second['messages'])
        self.assertEqual(second['new_archived_turns'], 0)
        second['messages'][-2]['tool_calls'][0]['function']['arguments'] = 'modified'
        self.assertNotEqual(state['messages'][-2]['tool_calls'][0]['function']['arguments'], 'modified')

    def test_generic_json_observations_archive_only_under_pressure_and_keep_readable_originals(self):
        import tempfile
        from pathlib import Path

        from spiritscout.blackboard import Blackboard
        from spiritscout.core.models import BlackboardLayer
        from spiritscout.gateway.normal_context import project_observations

        with tempfile.TemporaryDirectory() as temporary:
            bb = Blackboard(Path(temporary) / 'bb.db')
            try:
                rows = [{'name': 'sandbox_exec', 'ok': index != 0, 'invocation_id': f'inv-{index}',
                         'result': f'original {index} start\n' + 'raw output\n' * 1200 + f'end {index}'} for index in range(10)]
                original = copy.deepcopy(rows)
                project_observations(bb, rows, budget=100000, actor='fixture', task_id='task')
                self.assertEqual(rows, original, '无窗口压力不重写热缓存的观察视图')
                project_observations(bb, rows, budget=28000, actor='fixture', task_id='task')
                self.assertEqual(rows[-4:], original[-4:])
                self.assertFalse(rows[0]['ok'], '归档不能抹掉失败事实')
                self.assertIn('result_reference', rows[0])
                for index, row in enumerate(rows):
                    if 'result_reference' in row:
                        ref = row['result_reference']
                        saved = bb.read(BlackboardLayer(ref['layer']), ref['record_id'])
                        self.assertEqual(saved['observation'], original[index], '完整原文能通过现有黑板分页工具读取')
                projected = copy.deepcopy(rows)
                project_observations(bb, rows, budget=28000, actor='fixture', task_id='task')
                self.assertEqual(rows, projected, '归档水位稳定，不在每次调用重写此前内容')
                project_observations(bb, rows, budget=8000, actor='fixture', task_id='task')
                self.assertEqual(rows[-1], original[-1], '小窗口仍保留最后一次实际输出')
                self.assertTrue(any('result_reference' in row for row in rows[-4:-1]))
            finally:
                bb.close()
