import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tcode_agent.agent.agent import Agent
from tcode_agent.providers.base import ChatResponse
from tcode_agent.runtime.async_resume import active_resume
from tcode_agent.runtime.goal_source_followup import PAPER_SEARCH
from tcode_agent.server import goal_mode, native_execution
from tcode_agent.session.manager import SessionManager
from tcode_agent.types import AgentInfo, ToolResult, ToolState


def test_workspace_read_review_compares_aliases_without_spending_approval(tmp_path, monkeypatch):
    from tcode_agent.server import goal_tool_review as review
    from tcode_agent.types import ToolCall

    monkeypatch.setenv('TCODE_DESKTOP_MANAGED', '1')
    scope = dict(tenant_id='t', user_id='u', workspace_id='w')
    goal = dict(id='g', objective='Find the workspace memo', criteria='', status='running', updated_at=time.time(),
                deadline=time.time() + 90, rounds_used=1, max_rounds=4, steps_per_round=6, run_ids=['round'])
    session = SimpleNamespace(id='s', workdir=str(tmp_path), metadata={'goal_mode': goal}, **scope)
    row = dict(id='review', identifier='review', status='pending_review', tool_server='tcode-native', tool_name='read',
               tool_args={'filePath': 'memo.txt', 'limit': 5}, review_data={**scope, 'session_id': 's',
                           'proxy_source': 'goal_tool_execution', 'origin_request_id': 'round',
                           'goal_tool_execution': {'goal_id': 'g', 'max_executions': 1}})
    monkeypatch.setattr(review.SessionManager, 'get', AsyncMock(return_value=session))
    monkeypatch.setattr(review.SharedTracker, 'load_review_store', lambda *_, status: {'reviews': [row] if status == row['status'] else []})
    enqueue = AsyncMock(return_value={'id': 'new-review'})
    monkeypatch.setattr('tcode_agent.mcp._review.enqueue_human_review_issue', enqueue)
    (tmp_path / 'memo.txt').write_text('fixture', encoding='utf-8')
    policy = SimpleNamespace(action='ask', source='permission', sandbox_decision=None, capability=None, metadata={})

    async def run():
        context = SimpleNamespace(session_id='s', abort=asyncio.Event(), extra={
            'workdir': str(tmp_path), 'request_id': 'round', '__goal_checkpoint__': lambda: None})

        async def read(path, limit=5):
            call = ToolCall(tool_name='read', call_id='call', arguments={'filePath': path, 'limit': limit})
            return await review.review_tool_call(call, context, policy, native_sandbox_tools=set())

        result = await read(str(tmp_path / 'memo.txt'))
        assert result.metadata['id'] == 'review'
        assert (await read('/workspace/memo.txt')).metadata['id'] == 'review'
        assert (await read('missing.txt')).metadata['workspace_file_missing']
        assert (await read(str(tmp_path / 'missing.txt'))).metadata['workspace_file_missing']
        row['status'] = 'approved'
        assert (await read(str(tmp_path / 'memo.txt'))).metadata['execution_skipped']
        assert 'tool_review_executions' not in goal
        goal['tool_review_executions'] = {'review': {'status': 'completed'}}
        assert (await read(str(tmp_path / 'memo.txt'))).metadata['execution_skipped']
        enqueue.assert_not_awaited()
        assert (await read(str(tmp_path / 'memo.txt'), limit=6)).metadata['id'] == 'new-review'
        enqueue.assert_awaited_once()

    asyncio.run(run())


@pytest.mark.parametrize("case", ["workspace", "artifact", "unchanged", "exhausted", "denied", "write_unknown", "budget",
                                  "missing", "missing_scoped", "missing_restricted", "missing_empty_search"])
def test_goal_method_recovery_is_not_limited_to_research_or_chat_deliverables(tmp_path, monkeypatch, case):
    monkeypatch.chdir(tmp_path)
    for key in ("TCODE_WORKDIR", "TCODE_CONFIG_ROOT"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.setattr(SessionManager, "_sessions", {})
    monkeypatch.setattr(SessionManager, "_lock", None)
    observed = "Recovered the input needed by the original task."
    original = ("inspect_file" if case.startswith("missing") else
                {"artifact": "result_item_read", "write_unknown": "write"}.get(case, "read"))
    alternatives = (["artifact_browse"] if case == "artifact" else ["grep", "glob"] if case == "workspace"
                    else ["glob", "grep"] if case == "missing_empty_search" else ["glob"])
    forbidden = {"bash", "mcp_job-protocol-mcp_submit_job"}

    async def scenario():
        steps = 3 if case == "budget" else 12
        objective = ("核对已有项目材料，将整理结果交付到任务工作区。" if not case.startswith("missing_") else
                     "核对当前工作区里的项目材料。" + ("只读取指定文件，不要搜索。" if case == 'missing_restricted' else ""))
        goal = dict(id="local-goal", objective=objective,
                    criteria="交付实际结果。", status="ready", updated_at=time.time(), deadline=time.time() + 90,
                    rounds_used=0, max_rounds=4, steps_per_round=steps)
        session = await SessionManager.create(workdir=str(tmp_path), agent_name="build", metadata={"goal_mode": goal})
        agent = Agent(AgentInfo(name="build", steps=steps), SimpleNamespace(name="fixture"), session.id, str(tmp_path))
        engine = agent._engine
        executed, offered_alternatives = [], []
        tool = lambda name: SimpleNamespace(name=name, provider_id="tcode.builtin")
        monkeypatch.setattr(engine, "_goal_has_chat_deliverable", lambda _contract: False)
        monkeypatch.setattr(engine, "_safe_get_tool_definitions", AsyncMock(return_value=[tool(original), *(tool(n) for n in forbidden)]))
        monkeypatch.setattr(agent, "_discoverable_tool_definitions", lambda: [tool(original), *(tool(n) for n in alternatives),
                                                                              *([tool('read')] if case.startswith('missing') else [])])
        monkeypatch.setattr(native_execution, "open_native_agent", AsyncMock(return_value=(agent, None)))
        policy = {'source_policy': {'scope': 'supplied_only'}} if case.startswith('missing_') else None
        monkeypatch.setattr(native_execution, "run_native_turn", lambda *, run_input, **_: engine.run(
            run_input.latest_user_text(), outcome_contract=policy))

        async def model(tools, *, iteration, **_):
            names = {item.name for item in tools}
            choices = [name for name in alternatives if name in names]
            if choices:
                offered_alternatives.append(names)
                assert not names & forbidden and original not in names
                if case.startswith('missing'):
                    if case == 'missing_empty_search':
                        assert names == (set(alternatives) if len(offered_alternatives) == 1 else {'grep'})
                    else:
                        assert names == {'glob'}
                name = choices[0]
            elif not executed or case == "unchanged" and len(executed) < 7:
                name = original
            else:
                report = observed if executed[-1] == alternatives[-1] and case not in {"exhausted", "denied"} else "当前步骤尚未完成。"
                return (report, None, ChatResponse(content=report)), []
            # In the unchanged case, distinct calls still return the same observation.
            args = {"filePath": f"input-{iteration}.txt"} if case == "unchanged" else {}
            return ("", [{"id": f"tool-{iteration}", "function": {"name": name, "arguments": args}}], ChatResponse(content="")), []

        async def execute(call, **_):
            executed.append(call.tool_name)
            if case == 'missing_empty_search' and call.tool_name == 'glob':
                call.state = ToolState.COMPLETED
                return ToolResult(title='No matches', output='', metadata={'count': 0})
            if case == 'missing_scoped' and call.tool_name == 'glob':
                assert call.arguments['path'] == '/workspace'
            if (case == "unchanged" and call.tool_name == original) or (
                call.tool_name == alternatives[-1] and case not in {"exhausted", "denied"}
            ):
                call.state = ToolState.COMPLETED
                return ToolResult(title="Read", output=observed if call.tool_name != original else "same observation",
                                  metadata={"semantic_readonly": True})
            call.state, call.error = ToolState.ERROR, "Current method was unable to proceed"
            metadata = {"permission_denied": True} if case == "denied" else (
                {"retryable": False, "submission_state_unknown": True} if case == "write_unknown" else
                {"workspace_file_missing": True, 'relative_path': 'old-name.txt'} if case.startswith('missing') else {})
            return ToolResult(title="Unavailable", output="", error=call.error, metadata=metadata)

        monkeypatch.setattr(engine, "_execute_turn_tool", execute)
        monkeypatch.setattr(engine, "_call_llm_with_guidance_race", model)
        await goal_mode.GoalModeService()._round(session, goal)
        saved = goal_mode.public_goal(await SessionManager.get(session.id))
        expected = [original] * (7 if case == "unchanged" else 1)
        if case not in {"denied", "write_unknown", "budget", "missing_restricted"}:
            expected += alternatives
        assert executed == expected
        assert len(offered_alternatives) == len(expected) - (7 if case == "unchanged" else 1)
        if case == "exhausted":
            assert saved["status"] == "blocked" and not saved["waiting_questions"]
            assert "没有可继续尝试的方法" in saved["reason"]
        if case in {"workspace", "artifact", "unchanged", "missing", "missing_scoped", "missing_empty_search"}:
            assert observed in agent.messages[-1].content

    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["alternate", "alternate_progress", "early_finish", "validation_gap", "rejected_call", "no_alternate",
                                  "budget", "normal", "async_resume"])
def test_consecutive_evidence_failures_do_not_restart_the_failed_route(tmp_path, monkeypatch, case):
    monkeypatch.chdir(tmp_path)
    for key in ("TCODE_WORKDIR", "TCODE_CONFIG_ROOT"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.setenv("TCODE_MAX_CONSECUTIVE_TOOL_FAILURES", "5" if case in {"early_finish", "validation_gap"} else "2")
    monkeypatch.setattr(SessionManager, "_sessions", {})
    monkeypatch.setattr(SessionManager, "_lock", None)
    alternative = "mcp_paper-download-mcp_download_paper"
    forbidden = "mcp_job-protocol-mcp_submit_job"
    definitions = [SimpleNamespace(name="webfetch", provider_id="tcode.builtin"),
                   SimpleNamespace(name=forbidden, provider_id="mcp")]
    if case != "no_alternate":
        definitions.append(SimpleNamespace(name=alternative, provider_id="mcp:paper-download-mcp"))

    async def scenario():
        research = "Find reliable sources for the history of a public park."
        goal = dict(id="goal-fixture", objective=research, criteria="Cite primary records.", status="ready",
                    updated_at=time.time(), deadline=time.time() + 90, rounds_used=0, max_rounds=4,
                    steps_per_round=3 if case == "budget" else 6)
        session = await SessionManager.create(workdir=str(tmp_path), agent_name="build", metadata={"goal_mode": goal})
        agent = Agent(AgentInfo(name="build", steps=goal["steps_per_round"]), SimpleNamespace(name="fixture"),
                      session.id, str(tmp_path))
        engine = agent._engine
        executed, offered = [], []
        monkeypatch.setattr(engine, "_safe_get_tool_definitions", AsyncMock(return_value=definitions))

        async def execute(call, **_):
            executed.append(call.tool_name)
            if call.tool_name == alternative and case in {"alternate_progress", "early_finish", "validation_gap"}:
                success = case != "early_finish"
                call.state = ToolState.COMPLETED
                call.output = "Retrieved the original record." if success else "Document not found."
                call.metadata = {"structuredContent": {"ok": success}}
                return ToolResult(title="Evidence lookup", output=call.output, metadata=call.metadata)
            call.state, call.error = ToolState.ERROR, "HTTP 403"
            return ToolResult(title="Failed evidence retrieval", output="", error=call.error)

        async def model(tools, *, iteration, **_):
            names = {tool.name for tool in tools}
            offered.append(names)
            if iteration <= 2:
                fn = {"name": "webfetch", "arguments": {"url": f"https://example.org/{iteration}"}}
            elif names and iteration == (4 if case == "early_finish" else 3):
                fn = {"name": forbidden if case == "rejected_call" else alternative, "arguments": {}}
            else:
                report = ("建园时间已由原始档案核对。" if case == "alternate_progress"
                          else "网页和其他现有入口未能取得原始档案；这一轮未核实建园时间。")
                return (report, None, ChatResponse(content=report)), []
            return ("", [{"id": f"call-{iteration}", "function": fn}], ChatResponse(content="")), []

        async def turn(*, run_input, **_):
            token = active_resume.set(case == "async_resume")
            try:
                await engine.run(run_input.latest_user_text())
            finally:
                active_resume.reset(token)

        monkeypatch.setattr(engine, "_execute_turn_tool", execute)
        monkeypatch.setattr(engine, "_call_llm_with_guidance_race", model)
        if case in {"alternate_progress", "validation_gap"}:
            async def verify(candidate, *_args, **_kwargs):
                from tcode_agent.guard.outcome_guard import OutcomeValidationResult
                assert "建园时间" in candidate
                if case == "validation_gap":
                    return OutcomeValidationResult("partial", unsupported_claims=["建园时间"])
                return OutcomeValidationResult("pass", goal_status="SATISFIED")
            monkeypatch.setattr("tcode_agent.guard.outcome_guard.validate_outcome", verify)
        monkeypatch.setattr(native_execution, "open_native_agent", AsyncMock(return_value=(agent, None)))
        monkeypatch.setattr(native_execution, "run_native_turn", turn)
        if case == "normal":
            await engine.run(research)
        else:
            await goal_mode.GoalModeService()._round(session, goal)
            saved = goal_mode.public_goal(await SessionManager.get(session.id))
            assert saved["rounds_used"] == 1
            if case == "alternate_progress":
                assert saved["status"] == "completed"
            elif case != "async_resume":
                assert saved["status"] == "blocked"
                assert ("关键来源尚未核实" in saved["reason"] or "仍缺支持关键结论" in saved["reason"])
                assert not saved["waiting_questions"]
                if case != "rejected_call":
                    assert "这一轮未核实建园时间" in agent.messages[-1].content
        assert executed == ["webfetch", "webfetch"] + (
            [alternative] if case.startswith("alternate") or case in {"early_finish", "validation_gap"} else [])
        if case in {"alternate", "alternate_progress", "rejected_call"}:
            assert offered[2] == {alternative}
        if case == "alternate":
            assert offered[3] == set()
        if case == "early_finish":
            assert offered[3:] == [{alternative}, set()]
        if case in {"no_alternate", "budget"}:
            assert offered[2] == set()
        if case in {"normal", "async_resume"}:
            assert len(offered) == 2

    asyncio.run(scenario())


def test_goal_does_not_retry_an_unreachable_origin_and_executes_independent_search(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for key in ("TCODE_WORKDIR", "TCODE_CONFIG_ROOT"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.setattr(SessionManager, "_sessions", {})
    monkeypatch.setattr(SessionManager, "_lock", None)
    objective = "Research the public literature on the history of the railway archives."
    addresses = ["https://archive.example/api/search?q=railway+archive",
                 "https://archive.example/api/search?q=railway+station",
                 "https://catalog.example/api/search?q=railway+archive"]
    ran = []

    async def scenario():
        goal = dict(id="archive", objective=objective, criteria="Confirm a catalog record.", status="ready",
                    updated_at=time.time(), deadline=time.time() + 90, rounds_used=0, max_rounds=4, steps_per_round=6)
        session = await SessionManager.create(workdir=str(tmp_path), agent_name="build", metadata={"goal_mode": goal})
        agent = Agent(AgentInfo(name="build", steps=6), SimpleNamespace(name="fixture"), session.id, str(tmp_path))
        engine = agent._engine
        web = SimpleNamespace(name="webfetch", provider_id="tcode.builtin")
        paper = SimpleNamespace(name=PAPER_SEARCH, provider_id="mcp:paper-search-mcp")
        monkeypatch.setattr(engine, "_safe_get_tool_definitions", AsyncMock(return_value=[web]))
        monkeypatch.setattr(agent, "_discoverable_tool_definitions", lambda: [web, paper])
        monkeypatch.setattr(native_execution, "open_native_agent", AsyncMock(return_value=(agent, None)))
        monkeypatch.setattr(native_execution, "run_native_turn", lambda *, run_input, **_: engine.run(run_input.latest_user_text()))

        async def model(_, *, iteration, **kwargs):
            if not ran:
                calls = [{"id": f"fetch-{i}", "function": {"name": "webfetch", "arguments": {"url": url}}}
                         for i, url in enumerate(addresses)]
                return ("", calls, ChatResponse(content="")), []
            reply = "The archive record was located." if ran[-1][0] == PAPER_SEARCH else "The primary search did not connect."
            return (reply, None, ChatResponse(content=reply)), []

        async def execute(call, **kwargs):
            ran.append((call.tool_name, call.arguments))
            if call.tool_name == "webfetch":
                call.state, call.error = ToolState.ERROR, "Connection refused"
                call.metadata = {"source_route_unavailable": True}
            else:
                call.state, call.output = ToolState.COMPLETED, "The archive record was located."
                call.metadata = {"structuredContent": {"ok": True}}
            return ToolResult(title="Evidence", output=call.output or "", error=call.error, metadata=call.metadata)

        async def verify(*args, **kwargs):
            from tcode_agent.guard.outcome_guard import OutcomeValidationResult
            if ran[-1][0] == PAPER_SEARCH:
                return OutcomeValidationResult("pass", goal_status="SATISFIED")
            return OutcomeValidationResult("partial", unsupported_claims=["No record located"])

        monkeypatch.setattr(engine, "_execute_turn_tool", execute)
        monkeypatch.setattr(engine, "_call_llm_with_guidance_race", model)
        monkeypatch.setattr("tcode_agent.guard.outcome_guard.validate_outcome", verify)
        service = goal_mode.GoalModeService()
        await service._round(session, goal)
        first = goal_mode.public_goal(await SessionManager.get(session.id))
        assert ran == [("webfetch", {"url": addresses[0]}), ("webfetch", {"url": addresses[2]})]
        assert first["status"] == "ready" and first["pending_source_followup"]["kind"] == "search"
        await service._round(session, first)
        second = goal_mode.public_goal(await SessionManager.get(session.id))
        assert ran[-1] == (PAPER_SEARCH, {"query": "railway archive"}) and len(ran) == 3
        assert second["status"] == "completed" and second["rounds_used"] == 2

    asyncio.run(scenario())
