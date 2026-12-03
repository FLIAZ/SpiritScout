"""经验来源、相关召回与原有调用／缓存契约。"""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from test_experience import distilled_item, supported_observation

from spiritscout.blackboard import Blackboard
from spiritscout.core.models import BlackboardLayer, RunMode
from spiritscout.gateway.context import estimate_input_tokens
from spiritscout.knowledge.experience import ExperienceStore, format_insights, read_page
from spiritscout.runtime import _distill_digest, _distill_experience, _recall_experience


def source(session='sess-source', state='observed'):
    return {'ref': 'topology:observation@1', 'source_session': session, 'evidence_state': state}


class ExperienceQualityTests(unittest.TestCase):
    def test_transfer_relations_survive_reopen_and_are_readable_by_reference(self):
        transfer = {'phenomenon': '两个组件解释同一数据', 'preconditions': '同一份可追溯原始样本',
                    'capability': '识别转换差异', 'failure_modes': '控制样本无效时没有结论',
                    'validation': '更换样本外观后仍获得相同条件关系'}
        key = self.store.add('转换差异的适用条件', context='数据归档', tags=['转换'], transfer=transfer,
                             source_session='sess-source', sources=[source()])
        reopened = ExperienceStore(self.path)
        self.addCleanup(reopened.close)
        item = reopened.search(key)[0]
        self.assertEqual(item['transfer'], transfer)
        self.assertEqual(reopened.search('控制样本无效')[0]['insight_id'], key)
        self.assertEqual(item['quality_status'], 'referenced')
        self.assertIn(key, format_insights([item])[0])
        before = reopened.count()
        with self.assertRaises(ValueError):
            reopened.add('不可丢弃的条件', transfer={'capability': '缺少前提与失效边界'})
        self.assertEqual(reopened.count(), before)
        self.store.add('转换差异的适用条件', context='数据归档')
        self.assertEqual(reopened.search(key)[0]['transfer'], transfer)

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / 'experience.db'
        self.store = ExperienceStore(self.path)
        self.addCleanup(self.store.close)

    def test_candidates_and_unrelated_observations_do_not_enter_automatic_context(self):
        self.store.add('没有依据的登录推断', tags=['登录'])
        valid = self.store.add('登录错误提示可以区分账号存在性', context='会员登录', tags=['web', '登录'],
                               source_session='sess-source', sources=[source()])
        for i in range(8):
            self.store.add(f'整数溢出的场景 {i}', context='二进制程序', tags=['pwn'],
                           source_session='sess-source', sources=[source()])
        snapshot = self.store.recall('核对会员登录接口')
        self.assertEqual([item['insight_id'] for item in snapshot], [valid])
        self.assertEqual(self.store.recall('无关场景'), [])
        self.assertEqual(self.store.recall('进行安全测试'), [])
        lines = format_insights(snapshot)
        self.assertIn('历史观察，需核验', lines[0])
        self.assertLess(sum(map(len, lines)), sum(map(len, format_insights(self.store.recent(limit=6)))))
        old_context = '\n'.join(format_insights(self.store.recent(limit=6)))
        self.assertLess(estimate_input_tokens([{'role': 'user', 'content': '\n'.join(lines)}]),
                        estimate_input_tokens([{'role': 'user', 'content': old_context}]))
        qualified = 'a' * 230 + '仅限只读验证'
        self.assertIn(qualified, format_insights([{'insight': qualified, 'quality_status': 'referenced',
                                                 'source_session': 'sess-source'}])[0],
                      'quality labels must not displace the observation or its qualifying condition')
        self.store.add('新的二进制观察', tags=['pwn'], source_session='sess-source', sources=[source()])
        self.assertEqual(self.store.recall('核对会员登录接口'), snapshot, 'unrelated concurrent writes cannot reorder matching context')

    def test_duplicate_can_gain_sources_but_cannot_revive_excluded_knowledge(self):
        key = self.store.add('登录观察', tags=['登录'])
        self.assertEqual(self.store.recent()[0]['quality_status'], 'candidate')
        self.store.add('登录观察', source_session='sess-source', sources=[source()])
        self.assertEqual(self.store.recall('登录')[0]['insight_id'], key)
        self.store.add('登录观察', source_session='sess-other', sources=[source('sess-other')])
        self.assertEqual(self.store.recent()[0]['source_session'], 'sess-source')
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("UPDATE insight_quality SET status='expired' WHERE insight_id=?", (key,))
        self.store.add('登录观察', source_session='sess-source', sources=[source()])
        self.assertEqual(self.store.recall('登录'), [])
        self.assertEqual(self.store.recent()[0]['quality_status'], 'expired')

    def test_conflicting_expired_or_wrong_session_sources_stay_candidates(self):
        for i, sources in enumerate(([source(state='expired')], [source(state='conflicting')], [source('another')])):
            self.store.add(f'登录观察 {i}', tags=['登录'], source_session='sess-source', sources=sources)
        self.assertEqual(self.store.recall('登录'), [])
        self.assertEqual({item['quality_status'] for item in self.store.recent()}, {'candidate'})

    def test_legacy_rows_remain_readable_without_becoming_verified(self):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute('INSERT INTO insights VALUES(?,?,?,?,?,?,?)',
                         ('old', '登录的旧观察', '', '["登录"]', 'old-session', '', 1))
        item = next(item for item in read_page(self.path)['items'] if item['insight_id'] == 'old')
        self.assertEqual(item['quality_status'], 'legacy')
        self.assertEqual(self.store.recall('登录'), [])
        self.assertEqual(self.store.search('旧观察')[0]['insight_id'], 'old')

    def test_old_schema_read_and_upgrade_do_not_rewrite_or_remove_legacy_rows(self):
        path = Path(self.folder.name) / 'old.db'
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute('CREATE TABLE insights (insight_id TEXT PRIMARY KEY, insight TEXT, context TEXT, '
                         'tags TEXT, source_session TEXT, source_model TEXT, ts REAL)')
            conn.execute('INSERT INTO insights VALUES(?,?,?,?,?,?,?)', ('old', '历史观察', '', '[]', '', '', 1))
        before = path.read_bytes()
        self.assertEqual(read_page(path)['items'][0]['quality_status'], 'legacy')
        self.assertEqual(path.read_bytes(), before, 'read-only inspection must not migrate a database')
        upgraded = ExperienceStore(path)
        self.addCleanup(upgraded.close)
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute('INSERT INTO insights VALUES(?,?,?,?,?,?,?)', ('old-writer', '旧进程仍可写入', '', '[]', '', '', 2))
        self.assertEqual(upgraded.count(), 2)
        self.assertEqual(upgraded.recall('历史观察'), [])

    def test_digest_catalog_contains_real_versioned_refs_but_no_credentials_or_answers(self):
        bb = Blackboard(Path(self.folder.name) / 'bb.db')
        self.addCleanup(bb.close)
        supported_observation(bb, '登录响应不同，只有有效账号对照时才能判读存在性')
        bb.write(BlackboardLayer.TOPOLOGY, 'answer', {'kind': 'finding', 'type': 'flag', 'text': 'secret-answer'})
        bb.write(BlackboardLayer.CREDENTIAL, 'password', {'value': 'secret-password'})
        bb.write(BlackboardLayer.RECON_CLUE, 'reply', {'clue_type': 'user_reply', 'text': 'private-reply'})
        infra = SimpleNamespace(blackboard=bb, authorization=SimpleNamespace(
            mode=SimpleNamespace(value='ctf'), src_platform='', target_description='fixture'))
        digest = _distill_digest(infra, SimpleNamespace(), None, '登录', 'completed')
        self.assertEqual(digest['evidence_catalog'][0]['ref'], 'topology:observation@1')
        self.assertNotIn('secret-', json.dumps(digest))
        self.assertNotIn('private-reply', json.dumps(digest))

    def test_exclusion_preserves_original_and_blocks_every_model_read_path(self):
        key = self.store.add('登录的危险泛化结论', tags=['登录'], source_session='sess-source', sources=[source()])
        self.store.exclude(key, '来源只证明局部观察，不能排除整个认证面')
        self.assertEqual(self.store.recall('登录'), [])
        self.assertEqual(self.store.search(key), [])
        self.assertEqual(self.store.lookup(key, source_validator=lambda source: True), [])
        self.assertEqual(read_page(self.path)['total'], 0)
        self.assertEqual(self.store.count(), 1)
        self.assertEqual(self.store.add('登录的危险泛化结论', tags=['登录'], source_session='sess-source',
                                        sources=[source()]), '')
        with closing(sqlite3.connect(self.path)) as conn:
            text, refs = conn.execute('SELECT i.insight,q.sources FROM insights i JOIN insight_quality q '
                                     'USING(insight_id) WHERE insight_id=?', (key,)).fetchone()
        self.assertEqual(text, '登录的危险泛化结论')
        self.assertEqual(json.loads(refs), [source()])

    def test_generic_contest_terms_do_not_recall_unrelated_lessons(self):
        self.store.add('不可恢复的附件分析结论', context='CTF 任务复盘', tags=['ctf', '复盘'],
                       source_session='sess-source', sources=[source()])
        self.assertEqual(self.store.recall('CTF Web 题目名称 描述 状态 执行'), [])
        key = self.store.add('属性键按字面处理时，点号不展开', context='对象属性绑定', tags=['属性'],
                             source_session='sess-source', sources=[source()])
        self.assertEqual([item['insight_id'] for item in self.store.recall('百年继承：父类与属性')], [key])

    def test_all_supporting_sources_must_still_be_valid(self):
        self.store.add('登录行为与响应差异', tags=['登录'], source_session='sess-source',
                       sources=[source(), {**source(), 'ref': 'topology:other@1'}])
        self.assertEqual(self.store.recall('登录', source_validator=lambda item: item['ref'].endswith('observation@1')), [])

    def test_projection_keeps_qualifiers_and_excludes_unreviewed_records(self):
        relation = distilled_item('属性差异只适用于同一解析器')['transfer']
        key = self.store.add('属性差异只适用于同一解析器', context='对象属性绑定', tags=['属性'],
                             source_session='sess-source', sources=[source()], transfer=relation)
        projected = format_insights(self.store.recall('属性'))[0]
        self.assertIn(relation['preconditions'], projected)
        self.assertIn(relation['failure_modes'], projected)
        self.assertIn(key, projected)
        self.assertEqual(format_insights([{'insight': '无依据的观点', 'quality_status': 'candidate'}]), [])

    def test_complete_observation_keeps_late_boundary_in_distillation_input(self):
        bb = Blackboard(Path(self.folder.name) / 'bb.db')
        self.addCleanup(bb.close)
        text = '属性解析观察：' + '中间证据' * 100 + '失效边界：切换实例后必须重新验证'
        supported_observation(bb, text)
        infra = SimpleNamespace(blackboard=bb, authorization=SimpleNamespace(
            mode=SimpleNamespace(value='ctf'), src_platform='', target_description='fixture'))
        digest = _distill_digest(infra, SimpleNamespace(), None, '属性', 'completed')
        self.assertEqual(digest['evidence_catalog'][0]['summary'], text)
        self.assertFalse(digest['evidence_catalog'][0]['truncated'])

    def test_runtime_checks_source_version_without_granting_or_reusing_old_authorization(self):
        workspace = Path(self.folder.name) / 'sessions' / 'sess-current'
        workspace.mkdir(parents=True)
        old = workspace.parent / 'sess-source'
        old.mkdir()
        bb = Blackboard(old / 'bb.db')
        self.addCleanup(bb.close)
        supported_observation(bb, '登录请求的已知账号与未知账号响应可稳定区分')
        self.store.add('登录观察', tags=['登录'], source_session='sess-source', sources=[source()])
        infra = SimpleNamespace(cfg=SimpleNamespace(workspace=SimpleNamespace(root=str(workspace)),
                                experience=SimpleNamespace(recall_limit=6)), blackboard=None)
        self.assertEqual(_recall_experience(infra, self.store, '登录'), [])
        bb.write(BlackboardLayer.TOPOLOGY, 'observation', {'kind': 'finding', 'type': 'fact',
                 'text': '原观察有冲突', 'evidence_state': 'conflicting'})
        self.assertEqual(_recall_experience(infra, self.store, '登录'), [])
        self.assertEqual(self.store.count(), 1, 'source changes must not delete the inspectable historical entry')

    def test_src_never_automatically_recalls_experience_but_archive_remains_searchable(self):
        self.store.add('登录的历史观察', tags=['登录'], source_session='sess-source', sources=[source()])
        infra = SimpleNamespace(authorization=SimpleNamespace(mode=RunMode.SRC))
        with patch.object(self.store, 'recall') as recall:
            self.assertEqual(_recall_experience(infra, self.store, '登录'), [])
        recall.assert_not_called()
        self.assertEqual(self.store.search('登录')[0]['insight'], '登录的历史观察')


class DistillSourceContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_call_requires_complete_relations_and_matching_quotes(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ExperienceStore(Path(tmp) / 'experience.db')
            self.addCleanup(store.close)
            valid = distilled_item('登录错误差异仅在同条件有效账号对照下有判读价值')
            invalid = {**valid, 'insight': '捏造来源的登录结论', 'source_refs': ['topology:invented@99']}
            no_boundary = {**valid, 'insight': '登录接口没有漏洞', 'transfer': {}}
            catalog = [{'ref': 'topology:observation@1', 'summary': valid['source_quotes'][0],
                        'evidence_state': 'supported'}]
            response = SimpleNamespace(content=json.dumps({'insights': [valid, invalid, no_boundary]}))
            with patch('spiritscout.gateway.gateway.chat_decision', AsyncMock(return_value=response)) as call:
                result = await _distill_experience(object(), store, {'evidence_catalog': catalog},
                                                   timeout_seconds=10, source_session='sess-source')
            call.assert_awaited_once()
            self.assertEqual(store.count(), 1)
            self.assertEqual(len(result['rejected']), 2)
            self.assertLessEqual(len(call.call_args.args[1][1]['content']), 8000)
            stored = store.recall('登录')[0]
            self.assertEqual(stored['transfer'], valid['transfer'])
            self.assertEqual(stored['sources'][0]['quote'], valid['source_quotes'][0])

    async def test_no_observations_or_truncated_snapshots_never_call_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ExperienceStore(Path(tmp) / 'experience.db')
            self.addCleanup(store.close)
            with patch('spiritscout.gateway.gateway.chat_decision', AsyncMock()) as call:
                for digest in ({'outcome': 'completed', 'tasks_recorded': 4},
                               {'evidence_catalog': [{'ref': 'topology:old@1', 'summary': '截断的旧摘要',
                                                     'truncated': True, 'evidence_state': 'supported'}]}):
                    result = await _distill_experience(object(), store, digest, timeout_seconds=10,
                                                       source_session='sess-source')
                    self.assertEqual(result['insights'], 0)
            call.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
