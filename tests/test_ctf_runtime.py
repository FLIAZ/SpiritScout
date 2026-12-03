from __future__ import annotations

import asyncio
import copy
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from spiritscout.agents.ring import attempt_key
from spiritscout.agents.sub.base import RoutePlan
from spiritscout.core.audit import NullAuditLogger
from spiritscout.core.models import AgentType, RunMode, Task
from spiritscout.core.pause import PauseGate
from spiritscout.ctf.agents import (
    CTFBaseAgent,
    _challenge_instance_blocker,
    _http_observation,
    _model_messages,
    _obs_text,
)
from spiritscout.ctf.flags import FlagManager, SubmitResult
from spiritscout.ctf.solver import SolverTurn
from spiritscout.runtime import _write_competition_summary
from spiritscout.tools.spec import ToolResult


class DiscoveryReportingTests(unittest.IsolatedAsyncioTestCase):
    async def test_paused_turn_does_not_advertise_or_dispatch_proposed_tool(self):
        gate, audit = PauseGate(), Mock()
        gate.pause()
        agent = SimpleNamespace(ctx=SimpleNamespace(audit=audit, pause_gate=gate),
                                agent_id="worker", challenge_id=lambda _task: "fixture",
                                _run_tool_call=AsyncMock(side_effect=RuntimeError("fixture dispatch")))
        turn = SolverTurn(agent, SimpleNamespace(task_id="task"),
                          SimpleNamespace(route_id="route", name="fixture"), RoutePlan("fixture", ""))
        turn.state = {"turn": 1}
        pending = asyncio.create_task(turn._execute_calls([{"id": "one", "name": "fixture"}], False))
        try:
            await asyncio.sleep(0)
            audit.log.assert_not_called()
            agent._run_tool_call.assert_not_awaited()
        finally:
            gate.resume()
            with self.assertRaisesRegex(RuntimeError, "fixture dispatch"):
                await pending
        self.assertEqual(audit.log.call_args.args[0], "agent.tool_call")
        agent._run_tool_call.assert_awaited_once()

    async def test_competition_native_shared_memory_uses_append_only_contract_and_existing_tool(self):
        from spiritscout.blackboard import Blackboard
        from spiritscout.blackboard.exchange import SCHEMAS

        with tempfile.TemporaryDirectory() as tmp:
            bb = Blackboard(Path(tmp) / 'bb.db')
            self.addCleanup(bb.close)
            agent = object.__new__(CTFBaseAgent)
            agent.agent_id, agent.agent_type = 'native', AgentType.CTF_WEB
            agent.ctx = SimpleNamespace(mode=RunMode.COMPETITION, blackboard=bb,
                gateway=SimpleNamespace(config=SimpleNamespace(lightweight_local=False)))
            agent.tool_schemas = SCHEMAS
            original_tools = json.dumps(agent.tool_schemas, sort_keys=True)
            state = {'messages': [{'role': 'system', 'content': '固定前缀'}]}
            agent._ensure_progress_guidance(state)
            first = json.loads(json.dumps(state))
            agent._ensure_progress_guidance(state)
            self.assertEqual(state, first)
            self.assertEqual(state['messages'][0]['content'], '固定前缀')
            self.assertTrue(state['shared_memory_contract_v1'])
            self.assertEqual(json.dumps(agent.tool_schemas, sort_keys=True), original_tools)
            task = Task(task_id='t', agent_type=AgentType.CTF_WEB, task_type='ctf_solve', target='fixture')
            result = await agent._run_tool_call_inner(task, SimpleNamespace(route_id='r', name='route'), state,
                {'name': 'blackboard_write', 'arguments': {
                    'memory_id': 'mechanism', 'base_version': 0, 'claim_kind': 'rejected',
                    'text': '输入 C 在条件 A 下未产生变化', 'scope': '实例 A', 'conditions': '输入 C',
                    'revalidate_when': '条件或输入依据变化', 'evidence_refs': ['execution']}})
            self.assertTrue(result.ok, result.text)
            agent.ctx.mode = RunMode.CTF
            agent.ctx.gateway.config.lightweight_local = True
            local = {'messages': [{'role': 'system', 'content': '固定前缀'}]}
            agent._ensure_progress_guidance(local)
            self.assertNotIn('shared_memory_contract_v1', local)
            self.assertNotIn('execution_data_guidance_v1', local)

    async def test_native_report_records_display_without_gateway_or_blackboard_calls(self):
        from spiritscout.gateway.progress import DISCOVERY_SCHEMA

        for mode in (RunMode.CTF, RunMode.COMPETITION):
            with self.subTest(mode=mode):
                agent = object.__new__(CTFBaseAgent)
                gateway = SimpleNamespace(chat=AsyncMock())
                blackboard = Mock()
                agent.ctx = SimpleNamespace(audit=Mock(), gateway=gateway, mode=mode, blackboard=blackboard)
                agent.agent_id = 'ctf-web-test'
                agent.tool_schemas = [DISCOVERY_SCHEMA]
                task = Task(task_id='t', agent_type=AgentType.CTF_WEB, task_type='ctf_solve', target='fixture')
                route = SimpleNamespace(route_id='r')
                args = {'key': 'identity', 'intent': '确认身份来源', 'title': '身份取自会话对象',
                        'basis': '实际响应的对照结果', 'importance': 4, 'confidence': 'observed',
                        'kind': 'discovery', 'evidence_refs': ['exec-one']}
                outcome = await agent._run_tool_call_inner(task, route, {'turn': 5},
                    {'name': 'report_discovery', 'arguments': args})
                self.assertTrue(outcome.ok)
                self.assertEqual(agent.ctx.audit.log.call_args.args[0], 'agent.discovery')
                self.assertEqual(agent.ctx.audit.log.call_args.args[2]['task_id'], 't')
                gateway.chat.assert_not_awaited()
                blackboard.write.assert_not_called()
                self.assertFalse(outcome.stop)
                self.assertNotIn('invocation_id', outcome.metadata)


class FailureAttributionTests(unittest.IsolatedAsyncioTestCase):
    async def run_result(self, result, *, light=False):
        agent = object.__new__(CTFBaseAgent)
        agent.ctx = SimpleNamespace(mode=RunMode.CTF, gateway=SimpleNamespace(
            config=SimpleNamespace(lightweight_local=light)), tools=SimpleNamespace(call=AsyncMock(return_value=result)))
        agent._tool_ctx = lambda task: {}
        state = {'observations': [], 'messages': []}
        outcome = await agent._tool_sandbox(None, SimpleNamespace(name='fixture'), state, 'python',
            {'code': 'fixture()', 'action': 'analysis', 'timeout': 1})
        agent.ctx.tools.call.assert_awaited_once()
        return outcome, state

    async def test_script_and_environment_failures_keep_facts_without_backend_root_cause(self):
        cases = [
            ('callback', ToolResult(tool='sandbox_exec', ok=False, returncode=-9, timed_out=True,
                stdout='phase=response_match; connected=true; sent_id=1; received=1; pending_ids=[1]',
                error='执行超时（1s），进程已终止'), 'pending_ids=[1]'),
            ('api', ToolResult(tool='sandbox_exec', ok=True, returncode=1,
                stderr='Traceback (most recent call last):\n' + '  caller frame\n' * 150
                    + "TypeError: connect() got an unexpected keyword argument 'extra_headers'"), 'extra_headers'),
            ('refused', ToolResult(tool='sandbox_exec', ok=True, returncode=1,
                stderr='ConnectionRefusedError: [Errno 111] Connection refused'), 'ConnectionRefusedError'),
            ('read-only', ToolResult(tool='sandbox_exec', ok=True, returncode=1,
                stderr="mkdir: cannot create directory 'work': Read-only file system"), 'Read-only file system'),
            ('permission', ToolResult(tool='sandbox_exec', ok=True, returncode=1,
                stderr="PermissionError: [Errno 13] Permission denied: 'input.bin'"), 'Permission denied'),
            ('exited', ToolResult(tool='sandbox_exec', ok=True, returncode=7,
                stdout='fixture service exited with code 7'), 'exited with code 7'),
        ]
        for name, result, diagnostic in cases:
            with self.subTest(name=name):
                result.invocation_id = 'inv-fixture'
                result.parsed = {'output_file': '/fixture/output.log', 'workdir': '/fixture/work'}
                outcome, _ = await self.run_result(result)
                self.assertFalse(outcome.ok)
                self.assertIn(diagnostic, outcome.text)
                self.assertEqual(outcome.metadata['failure_evidence'], {
                    'exit_code': result.returncode, 'timed_out': result.timed_out, 'attribution': 'undetermined'})
                self.assertEqual(outcome.metadata['invocation_id'], 'inv-fixture')
                self.assertEqual(outcome.metadata['output_file'], '/fixture/output.log')
                self.assertNotIn('超时通常意味着', outcome.text)
                if name in {'read-only', 'permission'}:
                    self.assertIn('/fixture/work', outcome.text)
                    self.assertIn('属主或模式', outcome.text)

    async def test_cloud_no_output_failure_keeps_execution_reference_and_error(self):
        result = ToolResult(tool='sandbox_exec', ok=False, returncode=-9, timed_out=True,
            error='fixture process did not finish', invocation_id='inv-timeout',
            parsed={'output_file': '/fixture/empty.log'})
        outcome, state = await self.run_result(result)
        self.assertIn('fixture process did not finish', outcome.text)
        self.assertIn('原因未定', outcome.text)
        self.assertEqual(outcome.metadata['invocation_id'], 'inv-timeout')
        self.assertEqual(outcome.metadata['output_file'], '/fixture/empty.log')
        self.assertIn('fixture process did not finish', state['observations'][0]['result'])

    async def test_lightweight_failure_response_is_unchanged(self):
        outcome, _ = await self.run_result(ToolResult(tool='sandbox_exec', ok=False,
            returncode=-9, timed_out=True, error='fixture process did not finish'), light=True)
        self.assertEqual(outcome.text, 'python: fixture() 执行失败：fixture process did not finish')
        self.assertEqual(outcome.metadata, {})
        timed_out, _ = await self.run_result(ToolResult(tool='sandbox_exec', ok=False, returncode=-9,
            stdout='waiting', timed_out=True), light=True)
        self.assertIn('超时通常意味着', timed_out.text)
        self.assertNotIn('failure_evidence', timed_out.metadata)


class HTTPAddressResolutionTests(unittest.TestCase):
    def test_explicit_platform_url_wins_over_simultaneous_relative_path(self) -> None:
        agent = object.__new__(CTFBaseAgent)
        task = Task(task_id="test-url", task_type="ctf_solve", target="http://challenge.test:8443",
                    agent_type=AgentType.CTF_WEB, payload={"challenge": {
                        "id": "c-09", "url": "http://challenge.test:8443"}})
        full = "https://platform.test/openapi/v1/challenges/start?unique_code=c-09"
        resolved = agent._resolve_http(task, {"path": "/openapi/v1/challenges/start", "url": full})
        self.assertEqual(resolved[0], full)
        self.assertEqual(agent._resolve_http(task, {"path": "/login"})[0],
                         "http://challenge.test:8443/login")
        self.assertIsNone(agent._resolve_http(task, {"path": "/login", "url": "invalid"}))
        for path in ("/include?file=data://text/plain;base64,ZXhhbXBsZQ==",
                     "/fetch?url=https://reference.test/item", "//reference.test/item"):
            with self.subTest(path=path):
                self.assertEqual(agent._resolve_http(task, {"path": path})[0],
                                 "http://challenge.test:8443" + path)
        self.assertIsNone(agent._resolve_http(task, {"path": "https://reference.test/item"}))


class CompetitionSummaryTests(unittest.TestCase):
    def test_summary_contains_scores_but_no_writeup_sections(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            flags = SimpleNamespace(
                stats=lambda: {"accepted": 1, "submitted": 1, "extracted": 2},
                accepted_flags=lambda: [SimpleNamespace(challenge_id="c1")])
            out = _write_competition_summary(
                Path(tmp) / "summary.md", contest="jeopardy",
                run_summary={"platform": {"platform": "fixture", "listed": 2}},
                flag_manager=flags,
                challenges=[{"id": "c1", "title": "题一"}])
            body = out.read_text(encoding="utf-8")

        self.assertIn("平台已确认 Flag：1", body)
        self.assertIn("题一（c1）：平台确认完成", body)
        self.assertNotIn("WriteUp", body)
        self.assertNotIn("复现步骤", body)

    def test_partial_flag_does_not_override_empty_platform_completion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            flags = SimpleNamespace(
                stats=lambda: {"accepted": 1},
                accepted_flags=lambda: [SimpleNamespace(challenge_id="c1")])
            out = _write_competition_summary(
                Path(tmp) / "summary.md", contest="jeopardy",
                run_summary={"platform": {
                    "listed": 2, "total_challenges": 2, "solved_ids": []}},
                flag_manager=flags, challenges=[{"id": "c1"}])
            body = out.read_text(encoding="utf-8")

        self.assertIn("平台完成：0 / 2", body)
        self.assertIn("c1（c1）：未确认完成", body)


class AcceptedFlagTerminationTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _agent(response: str) -> CTFBaseAgent:
        async def submit(flag: str, challenge: str) -> SubmitResult:
            return SubmitResult(True, response)

        agent = object.__new__(CTFBaseAgent)
        agent.agent_id = "ctf-web-test"
        agent.agent_type = AgentType.CTF_WEB
        agent.flag_manager = FlagManager(
            submit_fn=submit, audit=NullAuditLogger())
        agent.ctx = SimpleNamespace(audit=NullAuditLogger(), mode=RunMode.COMPETITION)
        agent._record_flag = Mock()
        return agent

    @staticmethod
    def _task(total: int) -> Task:
        return Task(
            task_id="t1", task_type="ctf_solve", target="http://x",
            agent_type=AgentType.CTF_WEB, round_no=0,
            payload={"challenge": {"id": "e1-03", "flag_count": total}})

    async def test_completed_single_flag_stops_without_writeup(self) -> None:
        agent = self._agent(json.dumps({
            "correct": True, "awarded": 250, "cumulative_score": 250,
            "correct_flag_count": 1, "total_flag_count": 1}))

        out = await agent._tool_submit_flag(
            self._task(1), SimpleNamespace(name="solve"), {},
            {"flag": "flag{demo}"})

        self.assertTrue(out.stop)
        self.assertIn("e1-03", out.final_text)
        self.assertIn("250", out.final_text)
        self.assertNotIn("WAF", out.final_text)
        self.assertNotIn("解题", out.final_text)

    async def test_multi_flag_partial_progress_keeps_solving(self) -> None:
        agent = self._agent(json.dumps({
            "correct": True, "awarded": 100, "cumulative_score": 100,
            "correct_flag_count": 1, "total_flag_count": 2}))

        out = await agent._tool_submit_flag(
            self._task(2), SimpleNamespace(name="solve"), {},
            {"flag": "flag{demo}"})

        self.assertFalse(out.stop)
        self.assertIn("本题尚未完成", out.text)
        self.assertNotIn("本题完成", out.text)

    async def test_normal_ctf_keeps_model_conclusion(self) -> None:
        agent = self._agent(json.dumps({
            "correct_flag_count": 1, "total_flag_count": 1}))
        agent.ctx.mode = RunMode.CTF

        out = await agent._tool_submit_flag(
            self._task(1), SimpleNamespace(name="solve"), {},
            {"flag": "flag{demo}"})

        self.assertFalse(out.stop)

    async def test_duplicate_accepted_flag_still_finishes_competition(self) -> None:
        agent = self._agent(json.dumps({
            "correct_flag_count": 1, "total_flag_count": 1}))
        agent.flag_manager.min_interval = 0
        agent.flag_manager.submit_fn = AsyncMock(return_value=SubmitResult(True, json.dumps({
            "correct_flag_count": 1, "total_flag_count": 1})))
        for challenge_id in ("e1-03", "e1-04", "e1-03", "e1-04"):
            task = self._task(1)
            task.payload["challenge"]["id"] = challenge_id
            out = await agent._tool_submit_flag(
                task, SimpleNamespace(name="solve"), {},
                {"flag": "flag{demo}"})
            self.assertTrue(out.stop)
        self.assertEqual([call.args for call in agent.flag_manager.submit_fn.await_args_list],
                         [("flag{demo}", "e1-03"), ("flag{demo}", "e1-04")])
        self.assertEqual(agent.flag_manager.stats()["accepted"], 2)

    async def test_unknown_completion_keeps_solving(self) -> None:
        agent = self._agent("平台确认正确，但未提供整题完成态")

        out = await agent._tool_submit_flag(
            self._task(0), SimpleNamespace(name="solve"), {},
            {"flag": "flag{demo}"})

        self.assertFalse(out.stop)

    async def test_completed_peer_route_skips_gateway_and_bootstrap(self) -> None:
        agent = self._agent(json.dumps({
            "correct_flag_count": 1, "total_flag_count": 1}))
        task = self._task(1)
        await agent._tool_submit_flag(
            task, SimpleNamespace(name="winner"), {}, {"flag": "flag{demo}"})
        state = {"concluded": False, "stall": "", "messages": [], "turn": 0}
        agent._inv_state = Mock(return_value=state)
        agent._save_inv_state = Mock()
        agent._record_conclusion = Mock()
        agent._inv_bootstrap = AsyncMock()
        agent.ctx.gateway = SimpleNamespace(chat=AsyncMock())
        route = SimpleNamespace(name="peer", conclusion_published=False)

        result = await agent._solve_turn_inner(task, route, None)

        self.assertTrue(result.final_note)
        self.assertTrue(state["concluded"])
        self.assertTrue(route.conclusion_published)
        agent._inv_bootstrap.assert_not_awaited()
        agent.ctx.gateway.chat.assert_not_awaited()


class ChallengeAvailabilityTests(unittest.TestCase):
    def test_platform_instance_not_found_is_a_blocker(self) -> None:
        text = (
            "题目实例未找到 challenge-gateway / route-check "
            "题目实例不存在、已经销毁，或访问域名不正确。"
            "请从比赛题目页重新启动实例后再进入。"
        )

        result = _challenge_instance_blocker(404, text)

        self.assertIn("赛题实例不可用", result)
        self.assertIn("重新启动实例", result)

    def test_normal_application_404_is_not_a_blocker(self) -> None:
        self.assertEqual(
            _challenge_instance_blocker(404, "Not Found: /missing-page"), "")

    def test_marker_without_error_status_is_not_a_blocker(self) -> None:
        self.assertEqual(
            _challenge_instance_blocker(200, "题目实例未找到"), "")


class SolverContextTests(unittest.TestCase):
    def setUp(self) -> None:
        self.messages = [
            {"role": "system", "content": "首轮角色与方法论"},
            {"role": "user", "content": "题面与入口"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},
            {"role": "tool", "tool_call_id": "c1", "content": "现场证据"},
        ]

    def test_first_model_call_keeps_initial_system_prompt(self) -> None:
        sent = _model_messages(self.messages, initialized=False)

        self.assertEqual(sent[0]["role"], "system")
        self.assertEqual(len(sent), 4)

    def test_later_calls_keep_constraints_and_evidence(self) -> None:
        sent = _model_messages(self.messages, initialized=True)

        self.assertEqual([message["role"] for message in sent],
                         ["system", "user", "assistant", "tool"])
        self.assertEqual(sent[-1]["content"], "现场证据")
        self.assertEqual(len(self.messages), 4, "过滤不能改写持久会话状态")

    def test_send_view_does_not_share_message_dicts_with_saved_state(self) -> None:
        sent = _model_messages(self.messages, initialized=True)

        sent[0]["content"] = "网关修改过的内容"

        self.assertEqual(self.messages[1]["content"], "题面与入口")

    def test_legacy_injected_experience_is_removed_only_from_send_view(self) -> None:
        content = '## 任务\n原题与授权\n\n## 实战经验（旧自动注入）\n误导性的不可恢复结论\n\n## 当前现场\n原始证据'
        self.messages[1]['content'] = content
        sent = _model_messages(self.messages, initialized=True)
        self.assertNotIn('误导性的不可恢复结论', sent[1]['content'])
        self.assertIn('原题与授权', sent[1]['content'])
        self.assertIn('原始证据', sent[1]['content'])
        self.assertEqual(self.messages[1]['content'], content)
        self.assertEqual(sent[2:], self.messages[2:])
        self.messages[1]['_experience_projection_v2'] = True
        self.messages[1]['content'] = '## 实战经验\n已筛选且带适用边界的观察'
        self.assertIn('带适用边界', _model_messages(self.messages, initialized=True)[1]['content'])

    def test_system_remains_protected_when_history_exceeds_budget(self) -> None:
        messages = [
            {"role": "system", "content": "S" * 100_000},
            {"role": "user", "content": "题面"},
            {"role": "assistant", "content": "判断"},
            {"role": "tool", "content": "E" * 1_000},
        ]

        CTFBaseAgent._compact_messages(messages, initialized=True)

        self.assertEqual(messages[0]["content"], "S" * 100_000)
        self.assertIn("已折叠", messages[-1]["content"])

    def test_fold_keeps_head_and_tail(self) -> None:
        body = "头" * 150 + "中" * 1_000 + "尾结论" + "！" * 100
        messages = [
            {"role": "system", "content": "S"},
            {"role": "user", "content": "题面"},
            {"role": "assistant", "content": "判断"},
            {"role": "tool", "content": body},
        ]

        # 制造超预算触发
        messages[1] = {"role": "user", "content": "题面" + "x" * 60_000}
        CTFBaseAgent._compact_messages(messages, initialized=True)

        folded = messages[3]["content"]
        self.assertIn("头", folded[:250])
        self.assertIn("尾结论", folded[-250:])
        self.assertIn("已折叠", folded)

    def test_injected_user_messages_are_not_lossily_folded(self) -> None:
        msgs = [
            {"role": "system", "content": "S"},
            {"role": "user", "content": "题面"},
        ]
        for i in range(5):
            msgs.append({"role": "user",
                         "content": f"同伴动态{i}" + "y" * 600})
        msgs.append({"role": "assistant", "content": "判断"})
        msgs.append({"role": "tool", "content": "E" * 1_000})
        msgs[1] = {"role": "user", "content": "题面" + "x" * 60_000}

        CTFBaseAgent._compact_messages(msgs, initialized=True)

        for index, message in enumerate(msgs[2:7]):
            self.assertEqual(message["content"], f"同伴动态{index}" + "y" * 600)
        self.assertNotIn("已折叠", msgs[5]["content"])
        self.assertNotIn("已折叠", msgs[6]["content"])
        self.assertTrue(msgs[5]["content"].startswith("同伴动态3"))
        self.assertTrue(msgs[6]["content"].startswith("同伴动态4"))


class RecordReplayTests(unittest.IsolatedAsyncioTestCase):
    """旧路线记录不绕过带身份、实例与完整参数的统一去重入口。"""

    @staticmethod
    def _agent() -> CTFBaseAgent:
        agent = object.__new__(CTFBaseAgent)
        agent.agent_id = "agent-test"
        agent.agent_type = AgentType.CTF_WEB
        agent.direction = "web"
        agent.flag_manager = None
        agent.cache = SimpleNamespace(get=Mock(return_value=None), put=Mock())
        agent.ctx = SimpleNamespace(
            audit=Mock(), ring=None, builtin_ctx={},
            blackboard=SimpleNamespace(write=Mock(), read=Mock(return_value=None)),
            tools=SimpleNamespace(call=AsyncMock(return_value=ToolResult(
                tool="http_probe", ok=True, parsed={"status_code": 200, "headers": {}},
                stdout="<html><title>fresh</title></html>", invocation_id="inv-fixture"))))
        return agent

    @staticmethod
    def _task() -> Task:
        return Task(task_id="task-1", task_type="ctf_solve", target="http://t",
                    agent_type=AgentType.CTF_WEB,
                    payload={"challenge": {"url": "http://t"}})

    async def test_http_failure_keeps_diagnostics_and_original_execution_reference(self):
        agent = self._agent()
        failure = {'error_type': 'ConnectTimeout', 'phase': 'connect', 'request_state': 'not_sent'}
        agent.ctx.tools.call.return_value = ToolResult(tool='http_probe', ok=False,
            error='ConnectTimeout：未发出请求', parsed={'http_failure': failure},
            invocation_id='inv-failed')
        state = {'observations': []}
        out = await agent._tool_http(self._task(), SimpleNamespace(name='solve'), state, {'path': '/api'})
        self.assertFalse(out.ok)
        self.assertIn('ConnectTimeout', out.text)
        self.assertIn('inv-failed', out.text)
        self.assertEqual(out.metadata['http_failure'], failure)
        self.assertEqual(state['observations'][0]['http_failure'], failure)
        agent.ctx.tools.call.assert_awaited_once()

    async def test_legacy_record_does_not_bypass_context_aware_registry(self) -> None:
        agent = self._agent()
        state = {"observations": [], "fetches": {}, "flags": [], "turn": 7}
        state["fetches"][attempt_key("GET", "http://t/static/x.js", None)] = {
            "round": 3, "obs": {"action": "GET /static/x.js", "status": 200,
                                "excerpt": "[标题] demo"}}

        out = await agent._tool_http(
            self._task(), SimpleNamespace(name="solve"), state,
            {"path": "/static/x.js"})

        self.assertTrue(out.ok)
        self.assertIn("fresh", out.text)
        agent.ctx.tools.call.assert_awaited_once()

    async def test_shared_result_is_disclosed_without_new_finding_or_reward(self) -> None:
        agent = self._agent()
        agent.ctx.tools.call.return_value = ToolResult(tool="http_probe", ok=True, stdout="cached form",
            parsed={"status_code": 200}, invocation_id="inv-reader", source_invocation_id="inv-owner", reuse="cache")
        out = await agent._tool_http(self._task(), SimpleNamespace(name="solve"),
            {"observations": [], "fetches": {}, "turn": 2}, {"path": "/login"})
        self.assertEqual(out.value, 0)
        self.assertIn("本次未发送请求", out.text)
        self.assertEqual(out.metadata["source_invocation_id"], "inv-owner")
        agent.ctx.blackboard.write.assert_not_called()

    async def test_refresh_requests_again_and_updates_record(self) -> None:
        agent = self._agent()
        state = {"observations": [], "fetches": {}, "flags": [], "turn": 7}
        key = attempt_key("GET", "http://t/static/x.js", None)
        state["fetches"][key] = {"round": 3,
                                 "obs": {"action": "a", "status": 200}}

        out = await agent._tool_http(
            self._task(), SimpleNamespace(name="solve"), state,
            {"path": "/static/x.js", "refresh": True})

        agent.ctx.tools.call.assert_awaited_once()
        self.assertTrue(out.ok)
        self.assertIn("fresh", out.text)
        self.assertTrue(agent.ctx.tools.call.call_args.kwargs["_fresh"])
        self.assertTrue(any(record["round"] == 7 for record in state["fetches"].values()))

    async def test_post_and_ranged_requests_are_never_replayed(self) -> None:
        agent = self._agent()
        state = {"observations": [], "fetches": {}, "flags": [], "turn": 2}
        state["fetches"][attempt_key("POST", "http://t/api/exec", None)] = {
            "round": 1, "obs": {"action": "a", "status": 200}}
        state["fetches"][attempt_key("GET", "http://t/big.js", None)] = {
            "round": 1, "obs": {"action": "a", "status": 200}}

        await agent._tool_http(
            self._task(), SimpleNamespace(name="solve"), state,
            {"method": "POST", "path": "/api/exec", "data": "cmd=ls",
             "action": "intrusive_write"})
        await agent._tool_http(
            self._task(), SimpleNamespace(name="solve"), state,
            {"path": "/big.js", "headers": {"Range": "bytes=0-100"}})

        self.assertEqual(agent.ctx.tools.call.await_count, 2)


class StepExtensionTests(unittest.TestCase):
    """解题环不设固定回合顶：占位步持续追加，收尾只由模型/停摆/停止决定。"""

    def test_no_fixed_turn_cap(self) -> None:
        plan = RoutePlan(name="solve", strategy="s",
                         steps=[{"action": "investigate"}])
        state = {"concluded": False, "stall": ""}

        for _ in range(50):
            CTFBaseAgent._extend_or_finish(plan, state, "第n回合")

        self.assertEqual(len(plan.steps), 51)
        self.assertFalse(state["concluded"])

    def test_concluded_or_stalled_stops_extension(self) -> None:
        plan = RoutePlan(name="solve", strategy="s", steps=[])
        state = {"concluded": True, "stall": ""}

        self.assertEqual(
            CTFBaseAgent._extend_or_finish(plan, state, "note"), "note")
        self.assertEqual(plan.steps, [])


class CTFPlanningContextTests(unittest.TestCase):
    """赛题证据进模型规划上下文：魔数注记是感知事实，方向由模型判断。"""

    def test_ctf_assembly_feeds_challenges_with_attachment_facts(self) -> None:
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch

        from spiritscout.core.models import RunMode
        from spiritscout.modes.assembler import ModeAssembler

        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / "crackme"
            binary.write_bytes(b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 32)
            original = [{"id": "c1", "title": "unknown",
                         "description": "分析附件", "attachments": [str(binary)]}]

            with (patch("spiritscout.modes.assembler.CTFWebAgent"),
                  patch("spiritscout.modes.assembler.CTFPwnAgent"),
                  patch("spiritscout.modes.assembler.CTFReverseAgent"),
                  patch("spiritscout.modes.assembler.CTFCryptoAgent"),
                  patch("spiritscout.modes.assembler.CTFMiscAgent")):
                assembly = ModeAssembler(SimpleNamespace(),
                                         enable_llm_planning=True).assemble(
                    RunMode.CTF, challenges=original)

            planning = assembly.competition_context["challenges"]
            self.assertEqual(planning[0]["id"], "c1")
            self.assertEqual(len(planning[0]["attachment_notes"]), 1)
            self.assertIn("ELF", planning[0]["attachment_notes"][0])
            # 原始清单不带注记（规划视图是副本，不就地改写）
            self.assertNotIn("attachment_notes", original[0])
            # 规则派单保留为兜底，不再短路模型规划
            self.assertIsNotNone(assembly.plan_provider)


class DirectionRotationTests(unittest.TestCase):
    """重攻方向按题目形态轮换：纯 URL 的 Web 题不交给杂项接手。"""

    def test_pure_url_web_challenge_stays_web(self) -> None:
        from spiritscout.modes.assembler import _candidate_directions

        challenge = {"id": "c1", "title": "Linux 之旅", "url": "http://x"}

        self.assertEqual(_candidate_directions(challenge), ["web"])

    def test_binary_attachments_rotate_through_binary_directions(self) -> None:
        from spiritscout.modes.assembler import _candidate_directions

        challenge = {"id": "c2", "title": "pwn 题", "attachments": ["/a/chall.elf"]}

        dirs = _candidate_directions(challenge)

        self.assertEqual(dirs[0], "pwn")
        self.assertIn("reverse", dirs)
        self.assertIn("misc", dirs)

    def test_attachment_misc_challenge_rotates_crypto(self) -> None:
        from spiritscout.modes.assembler import _candidate_directions

        challenge = {"id": "c3", "title": "神秘文件",
                     "attachments": ["/a/blob.zip"]}

        dirs = _candidate_directions(challenge)

        self.assertEqual(dirs[0], "misc")
        self.assertIn("crypto", dirs)

    def test_binary_attachment_with_instance_url_is_pwn_not_web(self) -> None:
        """附件是硬方向证据：带实例地址的二进制题不能被 http 关键词判成 Web。"""
        from spiritscout.modes.assembler import classify_challenge

        challenge = {"id": "c4", "title": "shellcode",
                     "url": "http://1.2.3.4:1337",
                     "description": "题面给的是 http://1.2.3.4:1337 实例地址",
                     "attachments": ["/a/chall.elf"]}

        self.assertEqual(classify_challenge(challenge), "pwn")

    def test_binary_attachment_with_reverse_keywords_is_reverse(self) -> None:
        """二进制附件给谁由题面说：逆向词指向 reverse，不再一律 pwn。"""
        from spiritscout.modes.assembler import classify_challenge

        challenge = {"id": "c8", "title": "easy crackme",
                     "description": "逆向分析附件，还原校验算法",
                     "attachments": ["/a/crackme"]}

        with self.subTest(ext=".elf"):
            self.assertEqual(classify_challenge(
                {**challenge, "attachments": ["/a/crackme.elf"]}), "reverse")
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / "crackme"
            binary.write_bytes(b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 64)
            self.assertEqual(classify_challenge(
                {**challenge, "attachments": [str(binary)]}), "reverse")

    def test_extensionless_binary_sniffed_by_magic(self) -> None:
        """无扩展名的二进制附件按魔数识别：默认 pwn，轮换候选含 reverse。"""
        import tempfile
        from pathlib import Path

        from spiritscout.modes.assembler import (
            _candidate_directions,
            classify_challenge,
        )

        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / "chall"
            binary.write_bytes(b"MZ\x90\x00\x03\x00\x00\x00" + b"\x00" * 64)
            challenge = {"id": "c9", "title": "unknown",
                         "attachments": [str(binary)]}

            self.assertEqual(classify_challenge(challenge), "pwn")
            dirs = _candidate_directions(challenge)
            self.assertEqual(dirs[0], "pwn")
            self.assertIn("reverse", dirs)

    def test_extensionless_forensics_file_falls_to_misc(self) -> None:
        """无扩展名的取证文件（图片/压缩包/流量）不是二进制嗅探目标：
        仍走 misc 兜底，且并行/轮换里 misc 常驻——魔数嗅探不得劫持杂项题。"""
        import tempfile
        from pathlib import Path

        from spiritscout.modes.assembler import (
            _candidate_directions,
            _parallel_directions,
            classify_challenge,
        )

        with tempfile.TemporaryDirectory() as tmp:
            stego = Path(tmp) / "secret"
            stego.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
            challenge = {"id": "c10", "title": "unknown",
                         "attachments": [str(stego)]}

            self.assertEqual(classify_challenge(challenge), "misc")
            self.assertIn("misc", _parallel_directions(challenge))
            self.assertIn("misc", _candidate_directions(challenge))

    def test_extensionless_macho_sniffed_as_binary(self) -> None:
        import tempfile
        from pathlib import Path

        from spiritscout.modes.assembler import classify_challenge

        with tempfile.TemporaryDirectory() as tmp:
            macho = Path(tmp) / "crack"
            macho.write_bytes(b"\xFE\xED\xFA\xCF" + b"\x00" * 64)

            self.assertEqual(classify_challenge(
                {"id": "c11", "title": "unknown",
                 "attachments": [str(macho)]}), "pwn")

    def test_url_link_in_description_does_not_hijack_forensics(self) -> None:
        from spiritscout.modes.assembler import classify_challenge

        challenge = {"id": "c5", "title": "流量分析",
                     "url": "http://x/download",
                     "attachments": ["/a/traffic.pcap"]}

        self.assertEqual(classify_challenge(challenge), "misc")

    def test_bare_url_without_other_signal_still_falls_back_to_web(self) -> None:
        from spiritscout.modes.assembler import classify_challenge

        self.assertEqual(classify_challenge(
            {"id": "c6", "url": "http://x"}), "web")

    def test_bare_url_mission_shell_classifies_web(self) -> None:
        """裸 URL 任务合成的壳赛题（不捆绑 url 字段）仍判 web——链接活在题面原文。"""
        from spiritscout.modes.assembler import classify_challenge

        challenge = {"id": "mission-1", "title": "任务描述赛题",
                     "description": "http://80-60acec72-53ee-4f86-a75e-dd90638bbe3f.challenge.ctfplus.cn/"}

        self.assertEqual(classify_challenge(challenge), "web")

    def test_web_source_zip_is_not_hijacked_by_attachment(self) -> None:
        """www.zip 发 Web 源码：题面关键词先于弱方向附件。"""
        from spiritscout.modes.assembler import classify_challenge

        challenge = {"id": "c7", "title": "easy web",
                     "description": "Web 源码审计题，附件是站点源码打包",
                     "attachments": ["/a/www.zip"]}

        self.assertEqual(classify_challenge(challenge), "web")

    def test_misc_shell_with_text_url_rotates_to_web(self) -> None:
        """题面原文带链接的杂项壳：轮换候选里必须有 Web 出口（不再只读 url 字段）。"""
        from spiritscout.modes.assembler import _candidate_directions

        challenge = {"id": "mission-1", "title": "神秘流量包",
                     "description": "附件在 http://cdn.example.test/dl 线索页",
                     "attachments": ["/a/traffic.pcap"]}

        candidates = _candidate_directions(challenge)
        self.assertEqual(candidates[0], "misc")
        self.assertIn("web", candidates)

    def test_misc_classified_with_text_url_opens_web_angle_round_zero(self) -> None:
        """判为杂项但题面有链接：首轮就并行 Web 视角（壳赛题同样生效）。"""
        from spiritscout.modes.assembler import _parallel_directions

        challenge = {"id": "mission-2", "title": "任务附件赛题",
                     "description": "题面线索 http://80-x.challenge.ctfplus.cn/",
                     "attachments": ["/a/blob.zip"]}

        self.assertEqual(_parallel_directions(challenge), ["web", "misc"])


class SpawnGuardTests(unittest.IsolatedAsyncioTestCase):
    """spawn：层级护栏（子→孙）与参数校验；深度不越界不派工。"""

    def _agent(self):
        agent = object.__new__(CTFBaseAgent)
        agent.agent_id = "a"
        agent.agent_type = AgentType.CTF_WEB
        agent.direction = "web"

        async def _no_solve(*a, **k):
            raise AssertionError("超深的 spawn 不应再起对话")
        agent._solve_turn = _no_solve
        return agent

    async def test_depth_cap_refuses_grandchild_of_grandchild(self) -> None:
        agent = self._agent()
        state = {"depth": 2, "child_seq": 0, "observations": []}
        out = await agent._tool_spawn(
            None, SimpleNamespace(name="solve"), state, {"brief": "再派一层"})

        self.assertFalse(out.ok)
        self.assertIn("上限", out.text)

    async def test_spawn_requires_brief(self) -> None:
        agent = self._agent()
        state = {"depth": 0, "child_seq": 0, "observations": []}

        out = await agent._tool_spawn(
            None, SimpleNamespace(name="solve"), state, {})

        self.assertFalse(out.ok)
        self.assertIn("brief", out.text)


class SpawnIdentityTests(unittest.IsolatedAsyncioTestCase):
    """spawn 的子路线必须有真实身份：_solve_turn 构造 ExecutionScope 与
    journal checkpoint 都读 route.route_id——缺了就 100% 摔 AttributeError，
    整个 spawn 分支连一次模型调用都到不了。"""

    async def test_spawn_child_route_carries_route_id(self) -> None:
        agent = object.__new__(CTFBaseAgent)
        agent.agent_id = "a"
        agent.agent_type = AgentType.CTF_WEB
        agent.direction = "web"
        agent.route_namespace = "ctf_web"
        agent.cache = SimpleNamespace(get=Mock(return_value=None), put=Mock())
        agent.ctx = SimpleNamespace(audit=Mock())
        seen: list[str] = []

        class _Stop(Exception):
            pass

        async def fake_solve(task, route, plan):
            seen.append(str(getattr(route, "route_id", "")))
            raise _Stop()

        agent._solve_turn = fake_solve
        task = Task(task_id="t1", task_type="ctf_solve", target="http://x",
                    agent_type=AgentType.CTF_WEB, payload={"challenge": {"id": "c1"}})
        state = {"depth": 0, "child_seq": 0, "observations": []}

        with self.assertRaises(_Stop):
            await agent._tool_spawn(task, SimpleNamespace(name="solve"), state,
                                    {"brief": "试点分支"})

        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0])


class AsyncSpawnTests(unittest.IsolatedAsyncioTestCase):
    async def test_async_child_is_independent_reports_once_and_parent_cancels_owned_work(self):
        from spiritscout.blackboard import Blackboard
        from spiritscout.core.models import BlackboardLayer, TaskStatus
        from spiritscout.tools.invocation import current_execution_scope
        from spiritscout.tools.journal import ExecutionJournal

        with tempfile.TemporaryDirectory() as folder:
            bb = Blackboard(Path(folder) / 'bb.db')
            self.addCleanup(bb.close)
            agent = object.__new__(CTFBaseAgent)
            agent.agent_id, agent.agent_type = 'spawn-agent', AgentType.CTF_WEB
            agent.ctx = SimpleNamespace(audit=Mock(), blackboard=bb,
                journal=ExecutionJournal(bb, Path(folder), 'spawn-run'), builtin_ctx={})
            task = Task(task_id='parent', task_type='ctf_solve', target='http://fixture',
                        agent_type=AgentType.CTF_WEB, payload={'challenge': {'id': 'same-challenge'},
                        'mission': '最终目标', 'investigation_contract': {'success_criteria': '父阶段目标'}})
            bb.write(BlackboardLayer.TASK_STATE, task.task_id, {'task': task.model_dump(mode='json')})
            states = {}
            agent._inv_state = lambda child, route: states.setdefault(child.task_id, {'concluded': False})
            started, release = asyncio.Event(), asyncio.Event()
            scopes = []

            async def inner(child, route, plan):
                self.assertNotEqual(child.task_id, task.task_id)
                self.assertEqual(child.payload['parent_task_id'], task.task_id)
                self.assertEqual(child.payload['mission'], '最终目标')
                self.assertNotIn('investigation_contract', child.payload)
                self.assertEqual(agent._tool_ctx(child)['workspace_scope'], child.task_id)
                scopes.append(current_execution_scope.get().task_id)
                started.set()
                await release.wait()
                states[child.task_id].update(concluded=True, conclusion_text='子问题已核对，父目标仍由父任务判断')

            agent._solve_turn_inner = inner
            state = {'observations': []}
            out = await agent._tool_spawn(task, SimpleNamespace(name='main'), state, {'brief': '独立子问题', 'wait': False})
            child_id = json.loads(out.text)['child_task_id']
            self.assertEqual(task.status, TaskStatus.PENDING)
            await started.wait()
            self.assertEqual(scopes, [child_id])
            self.assertEqual(bb.read(BlackboardLayer.TASK_STATE, child_id)['task']['status'], 'running')
            release.set()
            await agent._spawn_runtimes[task.task_id].join(child_id)
            self.assertEqual(bb.read(BlackboardLayer.TASK_STATE, child_id)['task']['status'], 'done')
            self.assertEqual(task.status, TaskStatus.PENDING)
            messages = bb.query(BlackboardLayer.TOPOLOGY, data_filter=('kind', 'team_message'))
            self.assertEqual(len(messages), 1)
            self.assertEqual(messages[0]['data']['from_task'], child_id)
            # 第二个分支在等待实验结果时关闭，必须收口已登记状态。
            release.clear()
            out = await agent._tool_spawn(task, SimpleNamespace(name='main'), state, {'brief': '待取消分支', 'wait': False})
            cancelled = json.loads(out.text)['child_task_id']
            await agent._close_child_tasks(task)
            self.assertEqual(bb.read(BlackboardLayer.TASK_STATE, cancelled)['task']['status'], 'cancelled')


class CrossReplayDisclosureTests(unittest.IsolatedAsyncioTestCase):
    """旧跨分支快照不再自动回放，统一工具层负责精确复用。"""

    @staticmethod
    def _agent(shared: str | None) -> CTFBaseAgent:
        agent = object.__new__(CTFBaseAgent)
        agent.agent_id = "agent-test"
        agent.agent_type = AgentType.CTF_WEB
        agent.direction = "web"
        agent.flag_manager = None

        def cache_get(ns: str, key: str):
            if shared and ns == "ctf_shared" and key.startswith("fetch|"):
                return shared
            return None

        agent.cache = SimpleNamespace(get=Mock(side_effect=cache_get), put=Mock())
        agent.ctx = SimpleNamespace(
            audit=Mock(), ring=None, builtin_ctx={},
            blackboard=SimpleNamespace(write=Mock(), read=Mock(return_value=None)),
            tools=SimpleNamespace(call=AsyncMock(return_value=ToolResult(
                tool="http_probe", ok=True, parsed={"status_code": 200, "headers": {}},
                stdout="<html><title>fresh</title></html>", invocation_id="inv-fixture"))))
        return agent

    @staticmethod
    def _task() -> Task:
        return Task(task_id="task-1", task_type="ctf_solve", target="http://t",
                    agent_type=AgentType.CTF_WEB,
                    payload={"challenge": {"url": "http://t"}})

    async def test_legacy_cross_branch_cache_cannot_override_registry(self) -> None:
        agent = self._agent("GET /kb → 200\n正文: 登录页快照")
        out = await agent._tool_http(
            self._task(), SimpleNamespace(name="solve"),
            {"observations": [], "fetches": {}, "flags": [], "turn": 2},
            {"path": "/kb"})
        self.assertTrue(out.ok)
        self.assertIn("fresh", out.text)
        agent.ctx.tools.call.assert_awaited_once()

    async def test_parameterized_get_is_never_cross_replayed(self) -> None:
        agent = self._agent("GET /kb → 200\n正文: 旧答案")
        out = await agent._tool_http(
            self._task(), SimpleNamespace(name="solve"),
            {"observations": [], "fetches": {}, "flags": [], "turn": 2},
            {"path": "/kb", "params": {"q": "flag"}})
        agent.ctx.tools.call.assert_awaited_once()
        self.assertIn("fresh", out.text)

    async def test_cross_branch_refresh_forces_live_request(self) -> None:
        agent = self._agent("GET /kb → 200\n正文: 登录前快照")
        out = await agent._tool_http(
            self._task(), SimpleNamespace(name="solve"),
            {"observations": [], "fetches": {}, "flags": [], "turn": 2},
            {"path": "/kb", "refresh": True})
        agent.ctx.tools.call.assert_awaited_once()
        self.assertIn("fresh", out.text)

    async def test_post_response_is_not_stored_for_cross_replay(self) -> None:
        """只有裸 GET 进回放池：表单提交/登录跳转的应答被 GET 回放会答错现场。"""
        agent = self._agent(None)
        out = await agent._tool_http(
            self._task(), SimpleNamespace(name="solve"),
            {"observations": [], "fetches": {}, "flags": [], "turn": 2},
            {"path": "/login", "method": "POST", "action": "analysis",
             "data": {"user": "admin"}})
        self.assertTrue(out.ok)
        agent.ctx.tools.call.assert_awaited_once()
        put_keys = [c.args[1] for c in agent.cache.put.call_args_list]
        self.assertFalse([k for k in put_keys if k.startswith("fetch|")])

    async def test_header_variant_record_is_not_cross_replayed(self) -> None:
        """共享回放键含请求头指纹：Range 等分段读取不被无头 GET 顶掉。"""
        agent = self._agent(None)
        stored = {"fetch|GET|http://t/kb|range:bytes=0-99":
                  "GET /kb → 206\n正文: 前 100 字节"}
        agent.cache = SimpleNamespace(
            get=Mock(side_effect=lambda ns, key: stored.get(key)), put=Mock())
        out = await agent._tool_http(
            self._task(), SimpleNamespace(name="solve"),
            {"observations": [], "fetches": {}, "flags": [], "turn": 2},
            {"path": "/kb"})
        agent.ctx.tools.call.assert_awaited_once()
        self.assertIn("fresh", out.text)
        put_keys = [c.args[1] for c in agent.cache.put.call_args_list]
        self.assertFalse([key for key in put_keys if key.startswith("fetch|")])


class EmptyReplyRepairTests(unittest.IsolatedAsyncioTestCase):
    async def test_ask_master_waits_for_hint_and_cleans_up_on_cancel_or_handoff(self):
        from spiritscout.agents.ring import RingLedger
        from spiritscout.ctf.tool_schemas import CTF_TOOL_SCHEMAS

        for outcome in ('answer', 'cancel', 'handoff'):
            with self.subTest(outcome=outcome):
                agent = self._agent([])
                agent.ctx.ring = ring = RingLedger()
                agent.tool_schemas = [schema for schema in CTF_TOOL_SCHEMAS if schema['function']['name'] == 'ask_master']
                task, route = self._task(), self._route()
                pending = asyncio.create_task(agent._run_tool_call_inner(task, route, self.state, {
                    'name': 'ask_master', 'arguments': {'question': '无法区分两个解释，应验证哪个前提？',
                        'tried': '已比较两次响应，结果相同', 'evidence_refs': ['existing-execution']}}))
                try:
                    await asyncio.sleep(0)
                    request = ring.guidance_requests_for(task.task_id)[0]
                    agent.ctx.gateway.chat.assert_not_awaited()
                    if outcome == 'answer':
                        ring.finish_guidance(request['id'], hint='先核对响应来自服务器还是本地缓存。')
                        reply = await asyncio.wait_for(pending, 1)
                        self.assertTrue(reply.ok)
                        self.assertIn('本地缓存', reply.text)
                    elif outcome == 'handoff':
                        ring.request_stage_handoff(task.task_id, {'status': 'partial', 'reason': '另行接力'})
                        reply = await asyncio.wait_for(pending, 1)
                        self.assertFalse(reply.ok)
                        self.assertIn('交接', reply.text)
                    else:
                        pending.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await pending
                    self.assertEqual(ring.guidance_requests_for(task.task_id), [])
                    self.assertEqual(ring._guidance_waiters, {})
                finally:
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)

    async def test_reference_hint_is_delivered_once_without_superseding_user_instruction(self):
        from spiritscout.agents.ring import RingLedger
        from spiritscout.ctf.contracts import _ToolOutcome

        replies = [SimpleNamespace(content='继续独立验证', tool_calls=[{'id': str(i), 'name': 'fixture', 'arguments': {}}])
                   for i in (1, 2)]
        agent = self._agent(replies)
        agent.ctx.ring = ring = RingLedger()
        task, route = self._task(), self._route()
        instruction = ring.steer('ctf_web', '用户要求保留原始证据', task_id=task.task_id)
        ring.advise(task.task_id, '先核对未验证的前提。')
        agent._run_tool_call = AsyncMock(return_value=_ToolOutcome(ok=True, text='真实观察'))
        plan = RoutePlan('solve', '', [{'action': 'investigate'}])
        for _ in range(2):
            await agent._solve_turn(task, route, plan)
        self.assertEqual(sum('先核对未验证的前提' in str(m.get('content'))
                             for m in self.state['messages']), 1)
        self.assertEqual(ring.pending_steering('ctf_web', task_id=task.task_id)['id'], instruction)
        self.assertEqual(agent._run_tool_call.await_count, 2, '参考提示不取消学生自行选择的实验')

    async def test_stage_contract_is_appended_once_and_local_stage_can_handoff_without_answer(self):
        agent = self._agent([self._reply('基线已交付：响应已保存；剩余未知为浏览器执行行为。')])
        agent.flag_manager = SimpleNamespace(local_only=True, multiple_answers=False, completed_ids=lambda: set())
        task = self._task()
        task.payload['investigation_contract'] = {'expected_information': '表单与响应',
            'decision_impact': '区分后续假设', 'remaining_unknowns': ['浏览器执行行为'],
            'next_minimal_experiment': '观察正常流程'}
        prefix = copy.deepcopy(self.state['messages'])
        agent._ensure_stage_contract(task, self.state)
        agent._ensure_stage_contract(task, self.state)
        self.assertEqual(self.state['messages'][:len(prefix)], prefix)
        self.assertEqual(len(self.state['messages']), len(prefix) + 1)
        self.assertIn(json.dumps(task.payload['investigation_contract'], ensure_ascii=False, sort_keys=True),
                      self.state['messages'][-1]['content'])
        result = await agent._solve_turn(task, self._route(), RoutePlan('solve', '', [{'action': 'investigate'}]))
        self.assertTrue(result.final_note)
        self.assertTrue(self.state['concluded'])
        self.assertEqual(self.state['stage_handoff']['status'], 'partial', '文字交付尚未经主控评估，不伪造阶段完成')
        self.assertEqual(self.state['stage_handoff']['remaining_unknowns'], ['浏览器执行行为'])
        self.assertEqual(agent.flag_manager.completed_ids(), set())

    async def test_master_handoff_waits_for_inflight_tool_and_suppresses_late_proposal(self):
        from spiritscout.agents.ring import RingLedger
        from spiritscout.ctf.contracts import _ToolOutcome

        agent = self._agent([])
        agent.ctx.ring = RingLedger()
        task, route = self._task(), self._route()
        begun, release = asyncio.Event(), asyncio.Event()
        async def execute(*args):
            begun.set()
            await release.wait()
            return _ToolOutcome(ok=True, text='实际操作结束', value=.25)
        agent._run_tool_call = AsyncMock(side_effect=execute)
        turn = SolverTurn(agent, task, route, RoutePlan('solve', '', [{'action': 'investigate'}]))
        turn.state = self.state
        self.state['turn'] = 1
        call = {'id': 'running', 'name': 'fixture', 'arguments': {}}
        self.state['messages'].append({'role': 'assistant', 'content': '运行验证', 'tool_calls': [
            {'id': 'running', 'type': 'function', 'function': {'name': 'fixture', 'arguments': '{}'}}]})
        pending = asyncio.create_task(turn._execute_calls([call], False))
        try:
            await asyncio.wait_for(begun.wait(), 1)
            agent.ctx.ring.request_stage_handoff(task.task_id, {'status': 'completed', 'reason': '基线已足够',
                'evidence_refs': ['actual-inv'], 'resolved_unknowns': ['入口'], 'remaining_unknowns': ['执行行为']})
            await asyncio.sleep(0)
            self.assertFalse(pending.done(), '不能取消已经发出的实际操作')
            release.set()
            self.assertTrue((await asyncio.wait_for(pending, 1)).final_note)
        finally:
            release.set()
            await asyncio.gather(pending, return_exceptions=True)
        self.assertTrue(self.state['concluded'])
        self.assertTrue(any(m.get('role') == 'tool' and m.get('content') == '实际操作结束'
                            for m in self.state['messages']))
        # 若交接是在模型生成工具提案时到达，提案必须补未执行回执后交接。
        agent._run_tool_call.reset_mock()
        self.state['messages'].append({'role': 'assistant', 'content': '旧提案', 'tool_calls': [
            {'id': 'late', 'type': 'function', 'function': {'name': 'fixture', 'arguments': '{}'}}]})
        self.assertTrue((await turn._execute_calls([{'id': 'late', 'name': 'fixture'}], False)).final_note)
        agent._run_tool_call.assert_not_awaited()
        from spiritscout.ctf.conversation import _complete_tool_history
        self.assertTrue(_complete_tool_history(self.state['messages']))

    async def test_successful_tools_do_not_become_goal_progress_or_information_gain(self):
        from spiritscout.core.models import RouteState
        from spiritscout.ctf.contracts import _ToolOutcome

        agent = self._agent([])
        agent.health_mgr = SimpleNamespace(evaluate=Mock())
        agent._run_tool_call = AsyncMock(return_value=_ToolOutcome(ok=True, text='HTTP 200', value=.25))
        turn = SolverTurn(agent, self._task(), self._route(), RoutePlan('solve', '', [{'action': 'investigate'}]))
        turn.state = self.state
        self.state['turn'] = 1
        result = await turn._execute_calls([{'id': 'read', 'name': 'fixture'}], False)
        self.assertTrue(result.ok)
        route = RouteState(route_id='metric', task_id='task-1', name='solve')
        for _ in range(40):
            agent._update_route(route, result, 1)
        self.assertEqual(route.steps_succeeded, 40)
        self.assertEqual(route.progress, 0)
        self.assertEqual(route.value_score, 0)

    """思考型模型空正文回合不是结论：注入提示再给一次机会，连续两次才收尾。"""

    async def test_cancelled_turn_restores_scope_without_fabricating_results(self) -> None:
        import asyncio

        from spiritscout.tools.invocation import ExecutionScope, current_execution_scope

        agent = self._agent([asyncio.CancelledError()])
        plan = RoutePlan(name="solve", strategy="", steps=[{"action": "investigate"}])
        parent = ExecutionScope(task_id="parent", route_id="outer")
        token = current_execution_scope.set(parent)
        try:
            with self.assertRaises(asyncio.CancelledError):
                await agent._solve_turn(self._task(), self._route(), plan)
            self.assertIs(current_execution_scope.get(), parent)
        finally:
            current_execution_scope.reset(token)
        self.assertEqual(self.state["turn"], 1)
        self.assertEqual(self.state["llm_failures"], 0)
        self.assertFalse(self.state["concluded"])
        self.assertFalse(any(m["role"] in ("assistant", "tool") for m in self.state["messages"]))

    def _agent(self, responses: list) -> CTFBaseAgent:
        agent = object.__new__(CTFBaseAgent)
        agent.agent_id = "agent-test"
        agent.agent_type = AgentType.CTF_WEB
        agent.direction = "web"
        agent.flag_manager = None
        agent.tool_schemas = []
        state = {"messages": [{"role": "system", "content": "s"},
                              {"role": "user", "content": "题面"}],
                 "seed": [], "observations": [], "flags": [],
                 "concluded": False, "stall": "", "turn": 0,
                 "llm_failures": 0, "empty_streak": 0,
                 "system_initialized": True, "fetches": {},
                 "empty_replies": 0, "peer_seen":
                     {"site": [], "notes": 0, "concl": 0, "flags": []}}
        self.state = state

        def cache_get(ns: str, key: str):
            return state if key.startswith("inv|") else None

        agent.cache = SimpleNamespace(get=Mock(side_effect=cache_get), put=Mock())
        agent.ctx = SimpleNamespace(
            audit=Mock(), ring=None, journal=None, builtin_ctx={},
            blackboard=SimpleNamespace(write=Mock(), read=Mock(return_value=None)),
            gateway=SimpleNamespace(chat=AsyncMock(side_effect=responses)))
        return agent

    @staticmethod
    def _task() -> Task:
        return Task(task_id="task-1", task_type="ctf_solve", target="http://t",
                    agent_type=AgentType.CTF_WEB,
                    payload={"challenge": {"url": "http://t"}})

    @staticmethod
    def _route() -> SimpleNamespace:
        return SimpleNamespace(name="solve", route_id="route-1")

    @staticmethod
    def _reply(content: str) -> SimpleNamespace:
        return SimpleNamespace(content=content, tool_calls=[],
                               finish_reason="stop")

    async def test_first_empty_reply_gets_nudge_not_conclusion(self) -> None:
        agent = self._agent([self._reply("")])
        plan = RoutePlan(name="solve", strategy="", steps=[{"action": "investigate"}])
        result = await agent._solve_turn(self._task(), self._route(), plan)
        self.assertFalse(self.state["concluded"])
        self.assertEqual(self.state["empty_replies"], 1)
        nudges = [m for m in self.state["messages"] if m.get("role") == "user"
                  and "没有收到你的输出" in str(m.get("content"))]
        self.assertEqual(len(nudges), 1)
        self.assertTrue(result.ok)

    async def test_second_empty_reply_concludes_with_fallback(self) -> None:
        agent = self._agent([self._reply(""), self._reply("")])
        plan = RoutePlan(name="solve", strategy="", steps=[{"action": "investigate"}])
        await agent._solve_turn(self._task(), self._route(), plan)
        await agent._solve_turn(self._task(), self._route(), plan)
        self.assertTrue(self.state["concluded"])
        self.assertIn("未输出结论文本", self.state["conclusion_text"])

    async def test_nonempty_reply_concludes_immediately(self) -> None:
        agent = self._agent([self._reply("结论：Flag 在 /kb 的提示里")])
        plan = RoutePlan(name="solve", strategy="", steps=[{"action": "investigate"}])
        await agent._solve_turn(self._task(), self._route(), plan)
        self.assertTrue(self.state["concluded"])
        self.assertIn("/kb", self.state["conclusion_text"])
        self.assertEqual(self.state["empty_replies"], 0)

    async def test_local_handoff_text_extends_route_until_explicit_completion(self) -> None:
        handoff = self._reply("接力资料已保存，尚未取得答案。")
        agent = self._agent([handoff, handoff])
        agent.flag_manager = SimpleNamespace(local_only=True, multiple_answers=False,
                                             completed_ids=lambda: set())
        plan = RoutePlan(name="solve", strategy="", steps=[{"action": "investigate"}])
        for turn in (1, 2):
            result = await agent._solve_turn(self._task(), self._route(), plan)
            self.assertTrue(result.ok)
            self.assertFalse(result.final_note)
            self.assertFalse(self.state["concluded"])
            self.assertEqual(len(plan.steps), turn + 1)
            self.assertNotIn("正在核对答案完整性", result.note)
        self.assertEqual(self.state["turn"], 2)
        self.assertFalse(any(call.args[0] == "agent.conclude"
                             for call in agent.ctx.audit.log.call_args_list))

    async def test_background_notification_is_injected_before_next_model_call(self) -> None:
        from spiritscout.tools.background import Job, ShellJobs

        agent = self._agent([self._reply("已收到后台输出")])
        task = self._task()
        with tempfile.TemporaryDirectory() as temp:
            agent.ctx.builtin_ctx["workspace_root"] = temp
            jobs = ShellJobs(temp,audit=NullAuditLogger())
            scope = agent._tool_ctx(task)["workspace_scope"]
            job = Job("fixture-job",scope,owner=agent.agent_id)
            jobs.notify(job,"condition",agent.agent_id,matched=True,contains="READY")
            try:
                plan = RoutePlan(name="solve",strategy="",steps=[{"action":"investigate"}])
                await agent._solve_turn(task,self._route(),plan)
                messages = agent.ctx.gateway.chat.call_args.args[0]
                self.assertIn("READY",json.dumps(messages,ensure_ascii=False))
                self.assertEqual(jobs.drain(agent.agent_id,scope),[])
            finally:
                await jobs.aclose()


class BlackboardDedupTests(unittest.TestCase):
    """同层同 dedup_key 只存一条：后续写入升级既有记录而非追加新条。"""

    def test_same_dedup_key_updates_single_record(self) -> None:
        import tempfile
        from pathlib import Path

        from spiritscout.blackboard.store import Blackboard
        from spiritscout.core.models import BlackboardLayer

        with tempfile.TemporaryDirectory() as tmp:
            bb = Blackboard(Path(tmp) / "bb.db")
            bb.write(BlackboardLayer.TOPOLOGY, "finding-a",
                     {"kind": "finding", "text": "首页 200"},
                     agent_type=AgentType.CTF_WEB, dedup_key="k1")
            bb.write(BlackboardLayer.TOPOLOGY, "finding-b",
                     {"kind": "finding", "text": "首页 200 再核"},
                     agent_type=AgentType.CTF_WEB, dedup_key="k1")
            self.assertEqual(bb.count(BlackboardLayer.TOPOLOGY), 1)
            row = bb.find_by_dedup_key(BlackboardLayer.TOPOLOGY, "k1")
            assert row is not None
            self.assertEqual(row["data"]["text"], "首页 200 再核")
            self.assertEqual(row["version"], 2)

    def test_distinct_dedup_keys_stay_separate(self) -> None:
        import tempfile
        from pathlib import Path

        from spiritscout.blackboard.store import Blackboard
        from spiritscout.core.models import BlackboardLayer

        with tempfile.TemporaryDirectory() as tmp:
            bb = Blackboard(Path(tmp) / "bb.db")
            bb.write(BlackboardLayer.TOPOLOGY, "finding-a", {"text": "a"},
                     agent_type=AgentType.CTF_WEB, dedup_key="k1")
            bb.write(BlackboardLayer.TOPOLOGY, "finding-b", {"text": "b"},
                     agent_type=AgentType.CTF_WEB, dedup_key="k2")
            self.assertEqual(bb.count(BlackboardLayer.TOPOLOGY), 2)

    def test_legacy_duplicates_redirect_to_most_recent_record(self) -> None:
        """历史重复（去重上线前的旧库）下，写入重定向须与读取同口径。

        读取按 updated_at 取最新一条；写入若重定向到旧条，收敛写回带着
        读取侧版本号就会撞 VersionConflict。
        """
        import json
        import tempfile
        from pathlib import Path

        from spiritscout.blackboard.store import Blackboard
        from spiritscout.core.models import BlackboardLayer

        with tempfile.TemporaryDirectory() as tmp:
            bb = Blackboard(Path(tmp) / "bb.db")
            bb.write(BlackboardLayer.TOPOLOGY, "finding-a", {"text": "旧"},
                     agent_type=AgentType.CTF_WEB, dedup_key="k1")
            # 模拟旧库残留：同键第二条记录（版本更高、更新时间更新）
            bb._conn.execute(
                "INSERT INTO bb_records (layer, record_id, version, dedup_key,"
                " data, updated_by, updated_at) VALUES (?,?,?,?,?,?,?)",
                (BlackboardLayer.TOPOLOGY.value, "legacy-b", 3, "k1",
                 json.dumps({"text": "历史重复"}), "", "9999-12-31T00:00:00+00:00"))
            bb._conn.commit()

            target = bb.find_by_dedup_key(BlackboardLayer.TOPOLOGY, "k1")
            assert target is not None
            self.assertEqual(target["record_id"], "legacy-b")

            bb.write(BlackboardLayer.TOPOLOGY, "finding-c", {"text": "收敛"},
                     agent_type=AgentType.CTF_WEB, dedup_key="k1",
                     expected_version=target["version"])
            row = bb.find_by_dedup_key(BlackboardLayer.TOPOLOGY, "k1")
            assert row is not None
            self.assertEqual(row["record_id"], "legacy-b")
            self.assertEqual(row["data"]["text"], "收敛")
            self.assertEqual(row["version"], 4)


class PeerAcceptedFlagValveTests(unittest.TestCase):
    """并行收敛阀只看同伴战果：本方向自己提交的 Flag 不算「同伴夺旗」。"""

    @staticmethod
    def _agent(records: list[dict]) -> CTFBaseAgent:
        agent = object.__new__(CTFBaseAgent)
        agent.agent_id = "a"
        agent.agent_type = AgentType.CTF_WEB
        agent.direction = "web"
        agent.cache = SimpleNamespace(get=Mock(return_value=list(records)), put=Mock())
        agent.ctx = SimpleNamespace(audit=NullAuditLogger())
        return agent

    @staticmethod
    def _record(value: str, *, by: str = "crypto", route: str = "solve",
                rnd: int = 2, verdict: str = "accepted") -> dict:
        return {"value": value, "by": by, "route": route,
                "round": rnd, "verdict": verdict}

    @staticmethod
    def _task() -> Task:
        return Task(task_id="t1", task_type="ctf_solve", target="http://x",
                    agent_type=AgentType.CTF_WEB, round_no=2,
                    payload={"challenge": {"id": "c1"}})

    def _fresh(self, records: list[dict]) -> list[str]:
        agent = self._agent(records)
        return agent._peer_accepted_flags(self._task(), {"flags": []})

    def test_own_direction_flag_is_not_a_convergence_signal(self) -> None:
        # 修复前：识别不看提交者，本路线刚提交成功的 Flag 下一回合
        # 被当「同伴夺旗」通报（结论文本谎报出处、多 Flag 题提前收工）
        self.assertEqual(self._fresh([self._record("flag{x}", by="web")]), [])

    def test_peer_direction_flag_with_same_route_name_is_a_signal(self) -> None:
        # route 名会撞：各方向路线默认全部叫 solve——按名字区分会把同伴
        # 战果统统滤掉（通报从此静默成死代码），归属只能看提交者方向
        self.assertEqual(
            self._fresh([self._record("flag{x}", by="crypto", route="solve")]),
            ["flag{x}"])

    def test_peer_pending_or_old_round_is_not(self) -> None:
        self.assertEqual(
            self._fresh([self._record("flag{x}", verdict="pending")]), [])
        self.assertEqual(self._fresh([self._record("flag{x}", rnd=1)]), [])

    def test_flag_already_held_by_this_route_is_not(self) -> None:
        agent = self._agent([self._record("flag{x}")])
        fresh = agent._peer_accepted_flags(self._task(), {"flags": ["flag{x}"]})
        self.assertEqual(fresh, [])

    def test_peer_win_is_reported_once_and_never_forced_to_conclude(self) -> None:
        """松绑收敛阀：同伴夺旗只是事实通报，收不收工由模型决定。"""
        agent = self._agent([self._record("flag{x}")])
        state: dict = {"flags": [], "turn": 3}
        notice = agent._peer_win_notice(
            self._task(), SimpleNamespace(name="solve"), state)
        self.assertIn("flag{x}", notice)
        self.assertIn("由你决定", notice)
        self.assertFalse(state.get("concluded"))
        # 同一枚 Flag 不每回合重复通报
        self.assertEqual(agent._peer_win_notice(
            self._task(), SimpleNamespace(name="solve"), state), "")

    def test_pending_peer_flag_is_not_reported_as_win(self) -> None:
        agent = self._agent([self._record("flag{x}", verdict="pending")])
        self.assertEqual(agent._peer_win_notice(
            self._task(), SimpleNamespace(name="solve"), {"flags": [], "turn": 1}), "")


class PeerUpdateWatermarkTests(unittest.TestCase):
    def test_same_role_new_route_receives_prior_notes_and_conclusions(self) -> None:
        state = {}
        agent = self._agent(["[web] 前一任务已经排除条件 A"], ["[web/solve] 后续需要核对条件 B"])
        first = agent._peer_updates(self._task(), state)
        self.assertIn("条件 A", first)
        self.assertIn("条件 B", first)
        self.assertEqual(agent._peer_updates(self._task(), state), "")

    """同伴笔记/结论按内容水位去重：共享缓冲区写满后 len 不再增长。

    按长度记账时写满即永久静默——同伴动态里再也看不到任何新笔记与
    新结论，接力信息断流。
    """

    @staticmethod
    def _task() -> Task:
        return Task(task_id="t1", task_type="ctf_solve", target="http://x",
                    agent_type=AgentType.CTF_WEB,
                    payload={"challenge": {"id": "c1"}})

    @staticmethod
    def _agent(notes: list[str], concl: list[str]) -> CTFBaseAgent:
        agent = object.__new__(CTFBaseAgent)
        agent.agent_id = "a"
        agent.agent_type = AgentType.CTF_WEB
        agent.direction = "web"

        def cache_get(ns: str, key: str):
            if key.startswith("notes|"):
                return list(notes)
            if key.startswith("shared|"):
                return list(concl)
            if key.startswith("site|"):
                return {}
            if key.startswith("flags|"):
                return []
            return None

        agent.cache = SimpleNamespace(get=Mock(side_effect=cache_get), put=Mock())
        agent.ctx = SimpleNamespace(audit=NullAuditLogger())
        return agent

    def test_new_note_and_conclusion_surface_after_buffer_saturation(self) -> None:
        old = [f"[crypto] 旧笔记 {i}" for i in range(20)]     # 已达 20 条上限
        concl = ["[crypto/solve] 旧结论"]
        state: dict = {}
        first = self._agent(old, concl)._peer_updates(self._task(), state)
        self.assertIn("旧笔记 19", first)
        # 新条目入列后缓冲长度不变（仍 20 条）：仍须作为动态出现
        fresh = old[1:] + ["[crypto] 新笔记：拿到管理员入口"]
        concl2 = concl + ["[crypto/solve] 新结论：已拿到 shell"]
        upd = self._agent(fresh, concl2)._peer_updates(self._task(), state)
        self.assertIn("管理员入口", upd)
        self.assertIn("新结论", upd)
        # 重复查看不重复播报
        again = self._agent(fresh, concl2)._peer_updates(self._task(), state)
        self.assertNotIn("管理员入口", again)
        self.assertNotIn("新结论", again)

    def test_legacy_length_watermark_migrates_without_replaying(self) -> None:
        """旧检查点按长度记账：迁移后已汇报条目不被当新动态重播一次。"""
        old = [f"[crypto] 旧笔记 {i}" for i in range(20)]
        state: dict = {"peer_seen": {"site": [], "notes": 20, "concl": 0,
                                     "flags": []}}
        upd = self._agent(old, [])._peer_updates(self._task(), state)
        self.assertNotIn("旧笔记", upd)
        fresh = old[1:] + ["[crypto] 新笔记：迁移后新入口"]
        upd2 = self._agent(fresh, [])._peer_updates(self._task(), state)
        self.assertIn("迁移后新入口", upd2)


class FindingDedupKeyTests(unittest.TestCase):
    """发现去重键跨进程稳定：内建 hash() 带随机盐，重启后同一发现重复落板。"""

    def test_dedup_key_uses_stable_digest(self) -> None:
        import zlib

        agent = object.__new__(CTFBaseAgent)
        agent.agent_id = "a"
        agent.agent_type = AgentType.CTF_WEB
        agent.direction = "web"
        calls: list[dict] = []
        agent.ctx = SimpleNamespace(blackboard=SimpleNamespace(
            write=Mock(side_effect=lambda layer, rid, data, **kw: calls.append({**kw, "data": data}))))
        task = Task(task_id="t1", task_type="ctf_solve", target="http://x",
                    agent_type=AgentType.CTF_WEB, parent_dag_node="dag-1",
                    payload={"challenge": {"id": "c1"}})

        agent._record_finding(task, "flag", "flag{deadbeef}", url="http://x/f")

        expected = f"finding|c1|flag|{zlib.crc32(b'http://x/f'):08x}"
        self.assertEqual(calls[0]["dedup_key"], expected)
        self.assertEqual(calls[0]["data"]["task_id"], "t1")
        self.assertEqual(calls[0]["data"]["parent_dag_node"], "dag-1")


class SendFileToolTests(unittest.TestCase):
    """send_file：仅放行 artifacts/ 内的真实文件，file.shared 审计留痕。"""

    @staticmethod
    def _agent(tmp: str) -> tuple[CTFBaseAgent, NullAuditLogger]:
        audit = NullAuditLogger()
        agent = object.__new__(CTFBaseAgent)
        agent.agent_id = "ctf-web-test"
        agent.ctx = SimpleNamespace(audit=audit, builtin_ctx={"workspace_root": tmp})
        return agent, audit

    @staticmethod
    def _task() -> Task:
        return Task(task_id="t1", task_type="ctf_solve", target="http://x",
                    agent_type=AgentType.CTF_WEB,
                    payload={"challenge": {"id": "e1-03"}})

    def test_send_file_in_tool_catalog(self) -> None:
        names = {schema["function"]["name"] for schema in CTFBaseAgent.tool_schemas}
        self.assertIn("send_file", names)

    def test_shares_artifact_and_rejects_escape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "artifacts").mkdir()
            (Path(tmp) / "artifacts" / "exp.py").write_text("print(1)", encoding="utf-8")
            (Path(tmp) / "meta.json").write_text("{}", encoding="utf-8")
            agent, audit = self._agent(tmp)
            route = SimpleNamespace(route_id="r1", name="solve")
            out = agent._tool_send_file(self._task(), route, {"turn": 1},
                                        {"path": "artifacts/exp.py", "note": "完整 exp"})
            self.assertTrue(out.ok)
            self.assertEqual(len(audit.records), 1)
            record = audit.records[0]
            self.assertEqual(record["type"], "file.shared")
            self.assertEqual(record["actor"], "ctf-web-test")
            self.assertEqual(record["detail"]["path"], "artifacts/exp.py")
            self.assertEqual(record["detail"]["size"], len(b"print(1)"))
            # 工作区其他文件、不存在文件、绝对路径、穿越路径都拒绝
            for bad in ("meta.json", "artifacts/missing.txt", f"{tmp}/meta.json",
                        "artifacts/../meta.json"):
                with self.subTest(path=bad):
                    self.assertFalse(agent._tool_send_file(
                        self._task(), route, {}, {"path": bad}).ok)


class EvidenceDrivenPathTests(unittest.IsolatedAsyncioTestCase):
    def test_repeated_agents_keep_unique_instance_owned_tool_contracts(self):
        import copy

        from spiritscout.ctf.agents import CTFWebAgent

        template = copy.deepcopy(CTFWebAgent.tool_schemas)
        ctx = SimpleNamespace(mode=RunMode.CTF, shared_cache=None,
            gateway=SimpleNamespace(config=SimpleNamespace(lightweight_local=False)),
            audit=NullAuditLogger(), builtin_ctx={}, blackboard=None, policy=None)
        ctx.for_agent = lambda role: ctx
        first = CTFWebAgent(ctx, flag_manager=FlagManager())
        second = CTFWebAgent(ctx, flag_manager=FlagManager())
        for agent in (first, second):
            names = [schema['function']['name'] for schema in agent._model_tool_schemas()]
            self.assertEqual(len(names), len(set(names)))
            self.assertEqual(names.count('history_read'), 1)
            self.assertEqual(names.count('evidence_memory'), 1)
        self.assertEqual(first.tool_schemas, second.tool_schemas)
        first.tool_schemas[0]['function']['description'] = 'instance-local edit'
        self.assertNotEqual(first.tool_schemas, second.tool_schemas)
        self.assertEqual(CTFWebAgent.tool_schemas, template)

    async def test_no_implicit_dictionary_and_explicit_paths_are_deduplicated(self):
        agent = object.__new__(CTFBaseAgent)
        agent.ctx = SimpleNamespace(tools=SimpleNamespace(call=AsyncMock(return_value=ToolResult(
            tool='http_probe', ok=True, parsed={'status_code': 404}))))
        agent.challenge_of = lambda task: {'url': 'http://fixture.test'}
        agent._tool_ctx = lambda task: {}
        for args in ({}, {'paths': []}, {'paths': ['//other.test'], 'reason': '核实接口'},
                     {'paths': ['/api', None], 'reason': '核实接口'}, {'paths': ['/api'], 'reason': ' '}):
            self.assertFalse((await agent._tool_probe_paths(None, None, {}, args)).ok)
        agent.ctx.tools.call.assert_not_awaited()
        result = await agent._tool_probe_paths(None, None, {}, {
            'paths': ['/api/config', '/api/config'], 'reason': '前端引用该配置接口，对比真实配置与页面默认值'})
        self.assertTrue(result.ok)
        agent.ctx.tools.call.assert_awaited_once_with('http_probe', {'url': 'http://fixture.test/api/config'})


class RedirectEvidenceVisibilityTests(unittest.TestCase):
    """登录/提交后的 302 + Set-Cookie 与原始 request.http 必须回传给模型。"""

    def test_http_observation_keeps_redirect_headers(self) -> None:
        res = SimpleNamespace(stdout="", parsed={
            "status_code": 403,
            "headers": {"server": "Apache"},
            "redirects": [{"status": 302, "url": "http://fixture.test/",
                           "location": "http://fixture.test/",
                           "set_cookie": "identification=abc; Path=/"}],
            "body_ref": "b" * 32, "body_path": "/tmp/body.txt", "body_chars": 1,
            "download_complete": True,
        })
        obs = _http_observation("POST", res, "http://fixture.test/", [])
        self.assertEqual(obs["redirects"][0]["set_cookie"], "identification=abc; Path=/")

    def test_obs_text_surfaces_redirect_set_cookie_and_raw_request_files(self) -> None:
        text = _obs_text({
            "action": "POST", "status": 403, "body_ref": "a" * 32,
            "body_path": "/tmp/session/http-responses/ref/body.txt",
            "headers": {"server": "Apache"},
            "redirects": [{"status": 302, "url": "http://fixture.test/",
                           "location": "http://fixture.test/",
                           "set_cookie": "identification=abc; Path=/"}],
            "excerpt": "body",
        })
        self.assertIn("302", text)
        self.assertIn("identification=abc", text)
        self.assertIn("request.http", text)


if __name__ == "__main__":
    unittest.main()
