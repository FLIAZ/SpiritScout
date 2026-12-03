from __future__ import annotations

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from spiritscout.agents.master.agent import MasterAgent
from spiritscout.agents.master.dag import TaskDAG
from spiritscout.core.exceptions import SpiritScoutError
from spiritscout.core.models import AgentType, RunMode, Scope, TaskStatus
from spiritscout.gateway.decision_events import decision_event_fingerprint
from spiritscout.policy.scope import ScopeGuard


class MasterReviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_src_stop_review_uses_coverage_once_and_preserves_model_stop_decision(self):
        master = object.__new__(MasterAgent)
        master.agent_id = 'master-test'
        master.ctx = SimpleNamespace(tactic_map=None, extra={}, gateway=Mock(), audit=Mock(),
            policy=SimpleNamespace(mode=RunMode.SRC), agents={}, pause_gate=None, enable_llm_planning=True)
        coverage = {'revision': 'coverage-v1', 'counts': {'without_attempts': 1},
                    'gaps': [{'ref': 'asset:orders@1', 'kind': 'without_attempts'}],
                    'gaps_total': 1, 'truncated': False}
        master._mission = lambda: '核对订单接口'
        master._world_state = lambda: {'api_coverage': coverage}
        master._project_rules = lambda: ''
        master._competition_status = lambda dag: {}
        master._route_digest = lambda state: []
        master._challenge_states = lambda dag: {}
        master._system_prompt = lambda: 'system'
        master._situation_digest = lambda: {}
        master._final_verdicts = Mock(return_value=[])
        state = {'round_no': 1, 'dag': TaskDAG().to_dict(), 'tasks_dispatched': [], 'round_views': [{}]}
        decide = AsyncMock(return_value=SimpleNamespace(content=json.dumps({
            'continue_iteration': False, 'reason': '当前缺少订单账号，接受该缺口并交接', 'dag_nodes': []})))
        with patch('spiritscout.agents.master.planning.chat_decision', decide):
            result = await master._review(state)
        self.assertFalse(result['continue_iteration'])
        self.assertEqual(decide.await_count, 1)
        messages = json.dumps(decide.call_args.args[1], ensure_ascii=False)
        self.assertIn('asset:orders@1', messages)
        self.assertIn('结束前复核 api_coverage', messages)
        event = master.ctx.audit.log.call_args.args[2]
        self.assertEqual(event['stop_review']['revision'], 'coverage-v1')
        self.assertEqual(event['stop_review']['gaps_total'], 1)
        original = decision_event_fingerprint({'api_coverage': coverage})
        self.assertNotEqual(original, decision_event_fingerprint({
            'api_coverage': {**coverage, 'revision': 'coverage-v2'}}))

    async def test_shared_planner_revises_failed_goal_in_place_instead_of_creating_another_stage(self):
        dag = TaskDAG()
        node = dag.add_node('TA0043', '核对样本')
        node.task_ids = ['previous-task']
        dag.mark(node.node_id, TaskStatus.FAILED)
        master = object.__new__(MasterAgent)
        master.agent_id = 'master'
        master.ctx = SimpleNamespace(audit=Mock(), enable_llm_planning=True, extra={}, pause_gate=None,
                                     policy=SimpleNamespace(mode=RunMode.SRC), tactic_map=None)
        master._final_verdicts = Mock(return_value=[])
        master._llm_review = AsyncMock(return_value={'continue_iteration': True, 'reason': '样本已补齐，接续原目标',
            'plan_updates': [{'node_id': node.node_id, 'revision': 0, 'reason': '重新核对完整样本',
                              'retry': True, 'success_criteria': '确定真实输入条件'}]})
        result = await master._review({'round_no': 0, 'dag': dag.to_dict(), 'tasks_dispatched': [], 'round_views': [{}]})
        revised = TaskDAG.from_dict(result['dag'])
        self.assertEqual(len(revised.all_nodes()), 1)
        self.assertEqual(revised.get(node.node_id).task_ids, ['previous-task'])
        self.assertEqual(revised.ready_nodes()[0].meta['investigation_contract']['success_criteria'], '确定真实输入条件')

    async def test_review_unavailable_does_not_converge_or_discard_pending_work(self) -> None:
        for pending in (False, True):
            for decision in (None, {}, {"continue_iteration": "false"}):
                with self.subTest(pending=pending, decision=decision):
                    dag = TaskDAG()
                    node = dag.add_node("TA0043", "已有任务")
                    if not pending:
                        dag.mark(node.node_id, TaskStatus.DONE)
                    master = object.__new__(MasterAgent)
                    master.agent_id = "master-test"
                    master.ctx = SimpleNamespace(
                        audit=Mock(), enable_llm_planning=True, extra={}, pause_gate=None)
                    master._final_verdicts = Mock(return_value=[])
                    master._llm_review = AsyncMock(return_value=decision)
                    state = {"round_no": 6, "dag": dag.to_dict(), "tasks_dispatched": [],
                             "round_views": [{}]}
                    with self.assertRaisesRegex(SpiritScoutError, "不能判定任务已收敛"):
                        await master._review(state)
                    self.assertEqual(TaskDAG.from_dict(state["dag"]).stats(), dag.stats())
                    self.assertFalse(any(c.args[2].get("action") == "review"
                                         for c in master.ctx.audit.log.call_args_list))

    def test_decision_event_ignores_display_noise_but_tracks_evidence_revision(self) -> None:
        base = {
            "testing_opportunities": {
                "prioritized": [{
                    "opportunity_ref": "opportunity:one",
                    "opportunity_revision": "rev-1",
                    "direction_state": "productive",
                    "priority_score": 80,
                }],
                "portfolio_review": {"active_targets": 1},
            },
            "intelligence_summary": {"api_surface": {"endpoints": 1}},
        }
        noisy = {**base, "environment": {"now": "later"},
                 "shared_facts": [{"text": "render-only"}]}
        changed = json.loads(json.dumps(base))
        changed["testing_opportunities"]["prioritized"][0][
            "opportunity_revision"] = "rev-2"

        self.assertEqual(decision_event_fingerprint(base),
                         decision_event_fingerprint(noisy))
        self.assertNotEqual(decision_event_fingerprint(base),
                            decision_event_fingerprint(changed))

    async def test_unchanged_idle_world_does_not_repeat_meta_planning(self) -> None:
        master = object.__new__(MasterAgent)
        master.agent_id = "master-test"
        master.ctx = SimpleNamespace(
            audit=Mock(), extra={}, tactic_map=None, pause_gate=None,
            policy=SimpleNamespace(mode=None),
        )
        world = {"expert_scorecard": {"formal_assets": 1}}
        fingerprint = decision_event_fingerprint(world)
        master._world_state = lambda: world
        master._cancel_stale_opportunity_nodes = Mock()
        master._write_dag_snapshot = Mock()
        master._scanner_context = lambda: {}
        master._challenge_states = lambda dag: {}
        master._situation_digest = lambda: {}
        master._meta_plan = MasterAgent._meta_plan.__get__(master)
        master._acquire_plan = AsyncMock(side_effect=AssertionError("不应重复规划"))
        state = {
            "target": "https://a.test", "round_no": 2,
            "dag": TaskDAG().to_dict(), "tasks_dispatched": [], "round_views": [],
            "continue_iteration": True, "stop_reason": "", "plan_source": "llm",
            "last_decision_event": fingerprint, "replan_requested": False,
        }

        result = await master._meta_plan(state)

        self.assertEqual(result["tasks_dispatched"], [])
        self.assertEqual(result["last_decision_event"], fingerprint)
        master._acquire_plan.assert_not_awaited()

    async def test_llm_review_receives_portfolio_attack_surface_review(self) -> None:
        master = object.__new__(MasterAgent)
        master.agent_id = "master-test"
        master.ctx = SimpleNamespace(
            tactic_map={"TA0043": (AgentType.RECON, "recon")},
            extra={"competition_context": {}}, gateway=Mock(), audit=Mock(),
            policy=SimpleNamespace(mode=None), agents={},
        )
        master._mission = lambda: "继续调查"
        master._world_state = lambda: {}
        master._project_rules = lambda: ""
        master._competition_status = lambda dag: {}
        master._route_digest = lambda state: []
        master._challenge_states = lambda dag: {}
        master._system_prompt = lambda: "system"
        master._situation_digest = lambda: {"testing_opportunities": {
            "portfolio_review": {
                "target_concentration": {"target": "https://a.test", "share": 0.8,
                                         "over_concentrated": True},
                "low_yield_capabilities": [{"capability": "web_boundary_test"}],
                "pivot_candidates": [{"recommendation": "改用 JS 能力"}],
            },
        }}
        captured = {}

        async def decide(gateway, messages, **kwargs):
            captured["messages"] = messages
            return SimpleNamespace(content=json.dumps({
                "continue_iteration": False, "reason": "fixture", "dag_nodes": [],
            }))

        state = {"target": "a.test", "round_no": 2, "dag": TaskDAG().to_dict()}
        with patch("spiritscout.agents.master.planning.chat_decision", side_effect=decide):
            result = await master._llm_review(state, {})

        self.assertFalse(result["continue_iteration"])
        rendered = json.dumps(captured["messages"], ensure_ascii=False)
        self.assertIn("portfolio_review", rendered)
        self.assertIn("改用 JS 能力", rendered)

        failure = SpiritScoutError("Upstream dependency unavailable")
        with patch("spiritscout.agents.master.planning.chat_decision", AsyncMock(side_effect=failure)):
            with self.assertRaisesRegex(SpiritScoutError, "主控复盘失败") as caught:
                await master._llm_review(state, {})
        self.assertIs(caught.exception.__cause__, failure)
        self.assertEqual(master.ctx.audit.log.call_args.args[0], "llm.review_failed")

    async def test_steering_keeps_observing_after_three_decisions_and_refill(self) -> None:
        master = object.__new__(MasterAgent)
        master.ctx = SimpleNamespace(audit=Mock(), ring=None)
        master._STEER_INTERVAL = 0.001
        ids = ["first"]
        observations = []
        enough = asyncio.Event()

        def digest(task_ids: list[str], **kwargs) -> dict:
            observations.append(list(task_ids))
            return {"tasks": [{"task_id": "first", "agent": "ctf_web", "executions": [{"tool_name": "read", "execution_status": "succeeded", "result_digest": str(len(observations))}]}]}

        async def decide(progress: dict, queue: object) -> list:
            if len(observations) == 3:
                ids.append("refill")
            if len(observations) >= 5:
                enough.set()
            return []

        master._progress_digest = digest
        master._llm_steer = AsyncMock(side_effect=decide)
        watcher = asyncio.create_task(master._steering_watch(ids))
        try:
            await asyncio.wait_for(enough.wait(), 1)
            self.assertGreaterEqual(master._llm_steer.await_count, 5)
            self.assertIn("refill", observations[-1])
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)

    async def test_reference_only_plan_dispatches_complete_original_challenge(self) -> None:
        original = {"id": "e1-01", "title": "真实赛题", "description": "完整题面" * 100,
                    "url": "http://challenge.test", "attachments": [{"path": "sample.bin"}],
                    "flag_count": 2, "custom_rule": {"new_format": True}}
        master = object.__new__(MasterAgent)
        master.agent_id = "master-test"
        master.ctx = SimpleNamespace(
            audit=Mock(), pause_gate=None, plan_override=None, enable_llm_planning=True,
            agents={AgentType.CTF_WEB: object()},
            tactic_map={"CTF-WEB": (AgentType.CTF_WEB, "ctf_solve")},
            extra={"recent_experience": ["best", "second", "third", "fourth", "fifth", "sixth"],
                   "mode_prompt": "动态规划", "competition_context": {"challenges": [original]}})
        master._user_input_revision = Mock(return_value="unchanged")
        master._llm_plan = AsyncMock(return_value={"dag_nodes": [
            {"tactic": "CTF-WEB", "challenge_id": "e1-01", "title": "首批开工"}]})
        master._ensure_business_gate = lambda nodes: nodes
        master._write_dag_snapshot = Mock()
        result = await master._meta_plan({
            "target": "https://bench.test", "round_no": 0, "dag": TaskDAG().to_dict()})
        task = result["tasks_dispatched"][0]["task"]
        self.assertEqual(task["target"], original["url"])
        self.assertNotIn("recent_experience", task["payload"])
        scoped = Mock(return_value=['scoped-best', 'scoped-second', 'scoped-third', 'scoped-fourth'])
        master.ctx.extra['experience_recall'] = scoped
        scoped_result = await master._meta_plan({
            'target': 'https://bench.test', 'round_no': 0, 'dag': TaskDAG().to_dict()})
        self.assertNotIn('recent_experience', scoped_result['tasks_dispatched'][0]['task']['payload'])
        scoped.assert_not_called()
        # 战术即方向：解析层给赛题副本补方向事实（与规则派单的 meta 口径一致）
        self.assertEqual(task["payload"]["challenge"], {**original, "direction": "web"})
        task["payload"]["challenge"]["attachments"][0]["path"] = "changed"
        self.assertEqual(original["attachments"][0]["path"], "sample.bin")

    def test_unknown_challenge_reference_is_rejected_and_legacy_plan_still_works(self) -> None:
        master = object.__new__(MasterAgent)
        master.ctx = SimpleNamespace(extra={})
        with self.assertRaisesRegex(SpiritScoutError, "不在当前赛题清单"):
            master._resolve_plan_challenges([{"tactic": "CTF-WEB", "challenge_id": "wrong"}])
        legacy = [{"tactic": "CTF-WEB", "meta": {"challenge": {"id": "legacy"}}}]
        self.assertEqual(master._resolve_plan_challenges(legacy), legacy)

    def test_src_plan_leaves_semantic_scope_to_model_without_granting_targets(self) -> None:
        master = object.__new__(MasterAgent)
        guard = ScopeGuard(Scope(allowed_domains=["*.example.test"]))
        master.ctx = SimpleNamespace(
            extra={}, policy=SimpleNamespace(mode=RunMode.SRC, guard=guard))

        plan = master._resolve_plan_challenges([{
            "tactic": "JS-REVERSE", "target": "www.rhinocloud.com.cn"}])
        self.assertEqual(plan[0]["target"], "www.rhinocloud.com.cn")
        self.assertFalse(guard.is_allowed(plan[0]["target"]),
                         "落图不等于扩围，用户确认集不能被规划写入")

        accepted = master._resolve_plan_challenges([{
            "tactic": "JS-REVERSE", "target": "api.example.test"}])
        self.assertEqual(accepted[0]["target"], "api.example.test")

    def test_model_selected_hypothesis_resolves_its_own_opportunity_not_an_investigation_clue(self) -> None:
        import tempfile
        from pathlib import Path

        from spiritscout.blackboard.hypotheses import upsert
        from spiritscout.blackboard.store import Blackboard

        with tempfile.TemporaryDirectory() as tmp:
            bb = Blackboard(Path(tmp) / "bb.db")
            self.addCleanup(bb.close)
            ref = upsert(bb, claim="客户端签名可能不是服务端身份校验",
                         subject="https://a.test/api/check", test_type="authorization",
                         expected_signal="删除签名后仍返回受保护内容", counter_signal="服务端拒绝",
                         next_minimal_experiment="复用合法基线，仅删除签名头做一次对照",
                         stop_condition="缺有效基线则阻塞", actor="recon", agent_type=AgentType.RECON)["hypothesis_ref"]
            master = object.__new__(MasterAgent)
            master.ctx = SimpleNamespace(blackboard=bb, extra={},
                                         policy=SimpleNamespace(mode=RunMode.SRC))
            master._world_state = lambda: {"testing_opportunities": {"prioritized": [{
                "opportunity_ref": "opportunity:hypothesis", "opportunity_revision": "fixture-rev",
                "kind": "vulnerability_hypothesis",
                "hypothesis_ref": ref, "subject": "https://a.test/api/check", "state": "open",
                "capability_candidates": [{"tactic": "TA0001", "execution": "dag"}],
            }]}}
            for opportunity_ref in [None, "opportunity:old-investigation-clue"]:
                with self.subTest(opportunity_ref=opportunity_ref):
                    plan = master._resolve_plan_challenges([{
                        "tactic": "TA0001", "hypothesis_ref": ref,
                        "opportunity_ref": opportunity_ref}])
                    self.assertEqual(plan[0]["opportunity_ref"], "opportunity:hypothesis")
                    self.assertEqual(plan[0]["hypothesis_ref"], ref)
                    self.assertEqual(plan[0]["target"], "https://a.test/api/check")

    async def test_invalid_target_returns_reason_for_model_replanning(self) -> None:
        master = object.__new__(MasterAgent)
        master.agent_id = "master-test"
        master.ctx = SimpleNamespace(
            audit=Mock(), pause_gate=None, plan_override=None,
            enable_llm_planning=True, agents={}, tactic_map={},
            extra={"mode_prompt": "按任务规则动态规划"})
        master._user_input_revision = Mock(return_value="unchanged")
        master._llm_plan = AsyncMock(return_value={"dag_nodes": [
            {"tactic": "TA0043", "target": "http://10.0.100.58, https://bench.test"}]})
        master._ensure_business_gate = lambda nodes: nodes
        master._write_dag_snapshot = Mock()
        result = await master._meta_plan({
            "target": "https://bench.test", "round_no": 0, "dag": TaskDAG().to_dict()})
        self.assertEqual(result["tasks_dispatched"], [])
        self.assertIn("target 必须是单个目标", master.ctx.extra["last_plan_result"]["rejected"])

    async def test_competition_with_pending_unsolved_skips_review_llm(self) -> None:
        dag = TaskDAG()
        dag.add_node(
            "CTF-WEB", "[web] next", meta={
                "challenge": {"id": "c2", "title": "next"}})
        audit = Mock()
        platform = SimpleNamespace(progress=Mock(return_value={
            "total_challenges": 2, "solved_ids": ["c1"],
            "unsolved_ids": ["c2"]}))
        master = object.__new__(MasterAgent)
        master.agent_id = "master-test"
        master.ctx = SimpleNamespace(
            audit=audit, enable_llm_planning=True,
            extra={"mode_prompt": "竞赛策略", "platform": platform},
            plan_override=lambda state: {"dag_nodes": []},
            tactic_map={"CTF-WEB": (AgentType.CTF_WEB, "ctf_solve")},
            pause_gate=None)
        master._final_verdicts = Mock(return_value=[])
        master._llm_review = AsyncMock()
        state = {
            "target": "https://bench.example", "round_no": 0,
            "dag": dag.to_dict(), "tasks_dispatched": [{"node_id": "finished"}],
            "round_views": [{"vuln_in_pipeline": 0,
                             "flags": {"extracted": 1, "accepted": 1}}],
            "continue_iteration": True, "stop_reason": "",
            "plan_source": "mode_assembly",
        }

        result = await master._review(state)

        master._llm_review.assert_not_awaited()
        self.assertTrue(result["continue_iteration"])
        review = [c.args[2] for c in audit.log.call_args_list
                  if c.args[2].get("action") == "review"][-1]
        self.assertTrue(review["auto_continue"])

        # 资源持续不可用而整轮无任务时，仍让模型判断平台错误和后续处置。
        master._llm_review.return_value = {
            "continue_iteration": False, "reason": "平台资源持续不可用"}
        state["tasks_dispatched"] = []
        stopped = await master._review(state)
        master._llm_review.assert_awaited_once()
        self.assertFalse(stopped["continue_iteration"])

    def test_failed_dependency_does_not_trigger_auto_continue(self) -> None:
        dag = TaskDAG()
        blocker = dag.add_node("CTF-WEB", "failed")
        dag.mark(blocker.node_id, TaskStatus.FAILED)
        dag.add_node("CTF-WEB", "blocked", depends_on=[blocker.node_id],
                     meta={"challenge": {"id": "c2"}})
        master = object.__new__(MasterAgent)
        master.ctx = SimpleNamespace(extra={
            "mode_prompt": "竞赛策略", "platform": SimpleNamespace(
                progress=lambda: {"unsolved_ids": ["c2"]})})

        self.assertFalse(master._competition_auto_continue(dag))

    async def test_deferred_challenge_cancels_nodes_and_closes_instance(self) -> None:
        dag = TaskDAG()
        dag.add_node(
            "CTF-WEB", "[web] stuck", meta={"challenge": {
                "id": "c1", "title": "stuck"}})
        platform = SimpleNamespace(close_instance=AsyncMock(return_value=True))
        master = object.__new__(MasterAgent)
        master.agent_id = "master-test"
        master.ctx = SimpleNamespace(
            audit=Mock(), extra={"mode_prompt": "竞赛策略", "platform": platform})

        await master._apply_competition_decisions(dag, {
            "defer_challenges": [{"id": "c1", "reason": "连续无新增信息", "release_instance": True}],
        })

        updated = dag.all_nodes()[0]
        self.assertEqual(updated.status, TaskStatus.CANCELLED)
        self.assertTrue(updated.meta["deferred"])
        self.assertEqual(updated.meta["defer_reason"], "连续无新增信息")
        platform.close_instance.assert_awaited_once()

    async def test_retry_challenge_clears_deferred_marker(self) -> None:
        dag = TaskDAG()
        dag.add_node(
            "CTF-WEB", "[web] retry", meta={
                "challenge": {"id": "c1", "title": "retry"},
                "deferred": True, "defer_reason": "旧阻塞"})
        master = object.__new__(MasterAgent)
        master.agent_id = "master-test"
        master.ctx = SimpleNamespace(
            audit=Mock(), extra={"mode_prompt": "竞赛策略"})

        await master._apply_competition_decisions(dag, {
            "retry_challenges": [{"id": "c1", "reason": "出现新线索"}],
        })

        self.assertFalse(dag.all_nodes()[0].meta["deferred"])
        self.assertNotIn("defer_reason", dag.all_nodes()[0].meta)

    async def test_review_nodes_enter_dag_with_mode_planner_present(self) -> None:
        """模型规划开启时复盘建议直接入图（规则派单在场也不再延后接管），
        继续决策由新节点自然承载到下一轮。"""
        dag = TaskDAG()
        finished = dag.add_node("FIRST", "finished direction")
        dag.mark(finished.node_id, TaskStatus.DONE)

        audit = Mock()
        master = object.__new__(MasterAgent)
        master.agent_id = "master-test"
        master.ctx = SimpleNamespace(
            audit=audit,
            enable_llm_planning=True,
            extra={"user_inbox": []},
            plan_override=lambda state: {"dag_nodes": []},
            tactic_map={"NEXT": (AgentType.RECON, "recon")},
            pause_gate=None,
        )
        master._final_verdicts = Mock(return_value=[])
        master._llm_review = AsyncMock(return_value={
            "continue_iteration": True,
            "reason": "目标尚未达成，已有新的可验证方向",
            "dag_nodes": [{"tactic": "NEXT", "title": "next direction"}],
        })

        view = {
            "vuln_in_pipeline": 0,
            "flags": {"extracted": 1, "accepted": 0},
        }
        state = {
            "target": "example.test",
            "round_no": 0,
            "dag": dag.to_dict(),
            "tasks_dispatched": [],
            "round_views": [view],
            "continue_iteration": True,
            "stop_reason": "",
            "plan_source": "mode_assembly",
        }

        result = await master._review(state)

        self.assertTrue(result["continue_iteration"])
        self.assertEqual(result["stop_reason"], "")
        self.assertEqual(result["round_no"], 1)
        # 复盘建议直接落图：下一轮有就绪节点可派
        next_dag = TaskDAG.from_dict(result["dag"])
        self.assertTrue(any(n.tactic == "NEXT" for n in next_dag.all_nodes()))
        applied = [c.args[2] for c in audit.log.call_args_list
                   if c.args[2].get("action") == "llm_nodes_applied"]
        self.assertEqual(len(applied), 1)


if __name__ == "__main__":
    unittest.main()
