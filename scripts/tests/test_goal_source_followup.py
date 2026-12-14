import asyncio
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from tcode_agent.agent.agent import Agent
from tcode_agent.guard.outcome_guard import OutcomeValidationResult
from tcode_agent.runtime.goal_source_followup import (
    BROWSER_READ, PAPER_RESOLVE, followup_call_allowed, followup_key, paper_pins, source_followup_plan, source_search_plan,
)
from tcode_agent.server import goal_mode, native_execution
from tcode_agent.session.manager import SessionManager
from tcode_agent.types import AgentInfo, Message, ToolCall, ToolState


DOI = "10.5555/public-fixture"
URL = "https://doi.org/" + DOI
SEARCH = "mcp_paper-search-mcp_search_papers"
DOWNLOAD = "mcp_paper-download-mcp_download_paper"


def discovery():
    return Message(role="tool", id="catalog-source", content="Archive catalog record",
                   tool_calls=[ToolCall(tool_name=SEARCH, call_id="source", arguments={}, state=ToolState.COMPLETED,
                       metadata={"structuredContent": {"ok": True, "papers": [{"title": "Public archive", "doi": DOI}]}})])


def connection_failure(query="public+archive", *, denied=False):
    return Message(role="tool", id="connection-failed", content="Search endpoint unavailable", tool_calls=[ToolCall(
        tool_name="webfetch", call_id="unavailable", arguments={"url": "https://example.org/api/search?q=" + query},
        state=ToolState.ERROR, error="HTTP 403" if denied else "connection failed",
        metadata={} if denied else {"source_route_unavailable": True},
    )])


def test_source_recovery_uses_only_grounded_public_search_terms_and_an_untried_admitted_tool():
    objective = "Research the public literature about the archive."
    plan = source_search_plan([connection_failure()], objective, tool_names={SEARCH, DOWNLOAD})
    assert plan == [{"query": "public archive", "routes": [SEARCH]}]
    assert followup_call_allowed(ToolCall(tool_name=SEARCH, call_id="alternate", arguments={"query": "public archive"}), plan)
    assert not followup_call_allowed(ToolCall(tool_name=SEARCH, call_id="alternate", arguments={"query": "other"}), plan)
    assert not source_search_plan([connection_failure(), discovery()], objective, tool_names={SEARCH})
    assert not source_search_plan([connection_failure(denied=True)], objective, tool_names={SEARCH})
    assert not source_search_plan([connection_failure("token%3Dprivate")], objective, tool_names={SEARCH})


def test_build_followup_only_from_receipts_and_do_not_repeat_failed_download():
    attempted = Message(role="tool", content="timeout", tool_calls=[ToolCall(tool_name=DOWNLOAD, call_id="download", arguments={"doi": DOI},
                        state=ToolState.ERROR, error="timeout")])
    plan = source_followup_plan([discovery(), attempted], f"Known: {URL}; ignored: https://unobserved.example",
                                tool_names={"webfetch", DOWNLOAD})
    assert plan == [{"url": URL, "doi": DOI, "title": "Public archive", "routes": ["webfetch"]}]
    assert followup_call_allowed(ToolCall(tool_name="webfetch", call_id="fetch", arguments={"url": URL}), plan)
    assert not followup_call_allowed(ToolCall(tool_name=DOWNLOAD, call_id="download", arguments={"doi": DOI}), plan)
    assert not followup_call_allowed(ToolCall(tool_name="webfetch", call_id="fetch", arguments={"url": "https://unobserved.example"}), plan)
    assert not followup_call_allowed(ToolCall(tool_name="webfetch", call_id="fetch", arguments={"url": URL}), plan, user_supplied_only=True)


@pytest.mark.parametrize("case", ["pass", "unavailable", "last_round", "no_source", "offline", "pause",
                                   "judge_unavailable", "checkpoint", "checkpoint_no_next", "stopped_by_tool",
                                   "search_then_read", "search_empty", "search_not_admitted"])
def test_goal_preserves_partial_delivery_and_only_schedules_one_bounded_source_round(monkeypatch, tmp_path, case):
    for key in ("TCODE_WORKDIR", "TCODE_CONFIG_ROOT"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(SessionManager, "_sessions", {})
    monkeypatch.setattr(SessionManager, "_lock", None)
    monkeypatch.setattr("tcode_agent.server.auth.session_result_verification_settings",
                        AsyncMock(return_value={"enabled": True, "mode": "standard"}))
    rounds = []

    async def validate(*args, **kwargs):
        if (len(rounds) == 2 and case == "pass") or (len(rounds) == 3 and case == "search_then_read"):
            return OutcomeValidationResult("pass", goal_status="SATISFIED")
        if case == "judge_unavailable":
            return OutcomeValidationResult("partial", validator="semantic_unavailable")
        return OutcomeValidationResult("partial", unsupported_claims=["The original record was not read."])

    async def run():
        searching = case.startswith("search_")
        goal = dict(id="g", objective="Research the public literature about the archive." if searching else "Check the public archive.", criteria="Quote the original record.",
                    status="ready", updated_at=time.time(), deadline=time.time()+90,
                    rounds_used=0, max_rounds=1 if case == "last_round" else 4, steps_per_round=6,
                    guidance=["只用附件，不要联网"] if case == "offline" else [])
        session = await SessionManager.create(workdir=str(tmp_path), agent_name="build", metadata={"goal_mode": goal})
        agent = Agent(AgentInfo(name="build", steps=6), NS(name="fixture"), session.id, str(tmp_path))
        service = goal_mode.GoalModeService()
        monkeypatch.setattr(native_execution, "open_native_agent", AsyncMock(return_value=(agent, None)))
        definitions = [NS(name="webfetch", provider_id="tcode.builtin")]
        if searching and case != "search_not_admitted":
            definitions.append(NS(name=SEARCH, provider_id="mcp:paper-search-mcp"))
        monkeypatch.setattr(agent, "_discoverable_tool_definitions", lambda: definitions)
        monkeypatch.setattr("tcode_agent.guard.outcome_guard.validate_outcome", validate)

        async def native_turn(*, run_input, **kwargs):
            metadata = agent._next_user_message_metadata
            rounds.append(metadata.get("goal_source_followup"))
            ordinal = len(rounds)
            if ordinal == 2:
                if searching:
                    assert rounds[-1] == [{"query": "public archive", "routes": [SEARCH]}]
                else:
                    assert rounds[-1][0]["url"] == URL and "有限补证" in run_input.latest_user_text()
            if ordinal == 3:
                assert rounds[-1][0]["url"] == URL
            draft = Message(id=f"draft-{ordinal}", role="assistant", content=f"Stage {ordinal}: {URL}",
                            metadata={"public_web_source_missing": ordinal == 1})
            draft._goal_chat_candidate = True
            agent.messages.append(Message(id=f"turn-{ordinal}", role="user", content=run_input.latest_user_text(), metadata=metadata))
            if ordinal == 1 and searching:
                draft._goal_chat_candidate = False
                agent.messages.append(connection_failure())
            elif ordinal == 1 and case != "no_source" or ordinal == 2 and case == "search_then_read":
                found = discovery()
                if ordinal == 2:
                    found.tool_calls[0].metadata["goal_source_route_attempted"] = True
                agent.messages.append(found)
            if ordinal == 1 and case == "stopped_by_tool":
                draft._goal_chat_candidate = False
                agent.messages.append(Message(role="tool", id="evidence-boundary", content="Access failed", tool_calls=[
                    ToolCall(tool_name="webfetch", call_id="boundary", arguments={"url": "https://example.org/earlier"},
                             state=ToolState.ERROR, error="unavailable", metadata={"goal_tool_recovery_boundary": True})]))
                agent._goal_checkpoint_callback({"state": "blocked", "progress": "Index read", "next_step": "Original not read"})
            agent.messages.append(draft)
            if case.startswith("checkpoint"):
                agent._goal_checkpoint_callback({"state": "continue", "progress": "Index read",
                                                  "next_step": "Read record" if case == "checkpoint" else ""})
            await SessionManager.mutate(session.id, lambda s: setattr(s, "messages", list(agent.messages)))

        monkeypatch.setattr(native_execution, "run_native_turn", native_turn)
        await service._round(session, goal)
        current = await SessionManager.get(session.id)
        first = goal_mode.public_goal(current)
        assert any(m.id == "draft-1" for m in current.messages)
        if case == "judge_unavailable":
            assert first["status"] == "needs_input" and "验收服务" in first["reason"]
            assert not first.get("pending_source_followup")
            return
        if case == "checkpoint_no_next":
            assert first["status"] == "blocked" and "没有明确可执行的下一步" in first["reason"]
            return
        if case in {"last_round", "no_source", "offline", "search_not_admitted"}:
            assert first["status"] == "blocked" and not first.get("pending_source_followup")
            return
        assert first["status"] == "ready" and first["rounds_used"] == 1
        assert first["stage_message_id"] == "draft-1"
        assert first["stage_message_ids"] == ["draft-1"]
        if case == "checkpoint":
            assert first["next_step"] == "Read record" and not first.get("pending_source_followup")
            return
        if searching:
            assert first["pending_source_followup"]["kind"] == "search"
            await service._round(session, first)
            second = goal_mode.public_goal(await SessionManager.get(session.id))
            assert second["source_search_revision"] == 1 and second["rounds_used"] == 2
            if case == "search_then_read":
                assert second["status"] == "ready" and second["pending_source_followup"]["kind"] == "read"
                await service._round(session, second)
                final = goal_mode.public_goal(await SessionManager.get(session.id))
                assert final["status"] == "completed" and final["rounds_used"] == 3
            else:
                assert second["status"] == "blocked" and not second.get("pending_source_followup")
            return
        assert first["pending_source_followup"]["sources"][0]["url"] == URL
        if case == "pause":
            await goal_mode.change_goal(session.id, goal_mode.owner(session), goal["id"], status="paused")
            await service._round(session, first)
            assert len(rounds) == 1
            return
        await service._round(session, first)
        second = goal_mode.public_goal(await SessionManager.get(session.id))
        assert second["status"] == ("completed" if case == "pass" else "blocked")
        assert second["rounds_used"] == 2 and second.get("pending_source_followup") is None
        assert second["source_followup_revision"] == 1
        # A blocked follow-up has not delivered an accepted conclusion. Keep
        # its explanation visible as a stage without an ordinary chat verdict.
        assert second["stage_message_ids"] == (["draft-1"] if case == "pass" else ["draft-1", "draft-2"])

    asyncio.run(run())


def paper_receipt(tool, call_id, content, args=None, *, attempted=False, error=None, extra=None):
    return Message(id=call_id, role="tool", content="Public source receipt", tool_calls=[ToolCall(
        tool_name=tool, call_id=call_id, arguments=args or {}, state=ToolState.ERROR if error else ToolState.COMPLETED,
        error=error, metadata={"structuredContent": content, **(extra or {}),
                                **({"goal_source_route_attempted": True} if attempted else {})},
    )])


def test_pinned_paper_tracks_exact_aliases_and_never_replaces_it_with_a_lookalike():
    doi = "10.5555/same-paper(1994)"
    pins = paper_pins(f"核对指定原文（PMID 555123），DOI: {doi}。")
    assert pins == {("pmid", "555123"), ("doi", doi)}
    unrelated = {"title": "Similar literature", "doi": "10.5555/unrelated", "pmid": "555124"}
    ads = paper_receipt(SEARCH, "unrelated", {"ok": True, "papers": [unrelated]})
    plan = source_followup_plan([ads], unrelated["title"], pins={('pmid', '555123')}, tool_names={PAPER_RESOLVE, DOWNLOAD})
    assert plan == [{"pmid": "555123", "routes": [PAPER_RESOLVE]}]
    correct = {"title": "Requested article", "doi": doi, "pmid": "555123", "url": "https://example.org/publisher/same-paper"}
    result = paper_receipt(PAPER_RESOLVE, "resolve", {"ok": True, "paper": correct}, {"pmid": "555123"})
    plan = source_followup_plan([ads, result], unrelated["title"], pins=pins, tool_names={"webfetch", DOWNLOAD})
    assert len(plan) == 1 and plan[0]["doi"] == doi and plan[0]["url"].endswith("same-paper%281994%29")
    assert not followup_call_allowed(ToolCall(tool_name=DOWNLOAD, call_id="bad", arguments={"doi": unrelated["doi"]}), plan)


@pytest.mark.parametrize("case", ["browser", "address_denied", "download_denied", "no_dispatch", "budget", "public_web"])
def test_goal_continues_with_new_routes_until_verified_or_exhausted(tmp_path, monkeypatch, case):
    for key in ("TCODE_WORKDIR", "TCODE_CONFIG_ROOT"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    monkeypatch.setattr(SessionManager, "_sessions", {})
    monkeypatch.setattr(SessionManager, "_lock", None)
    checked_url = "https://example.org/publisher/fixture-record"
    web_candidates = ["https://example.org/archives/earlier", "https://example.net/archives/official"]
    paper = {"title": "Original archive record", "doi": DOI, "pmid": "12345", "url": checked_url}
    planned = []
    web_visited = []
    preflight = AsyncMock(return_value=case != "address_denied")
    monkeypatch.setattr("tcode_agent.browser.fallback.public_browser_endpoint", preflight)
    monkeypatch.setattr("tcode_agent.server.auth.session_result_verification_settings",
                        AsyncMock(return_value={"enabled": True, "mode": "standard"}))

    async def run():
        goal = dict(id="pinned", objective=("核对市政档案官网的公开正文。" if case == "public_web" else "核对指定文章 PMID 12345 的公开正文。"), criteria="Quote the original record.",
                    status="ready", updated_at=time.time(), deadline=time.time() + 90, rounds_used=0,
                    max_rounds=2 if case == "budget" else 7, steps_per_round=6)
        session = await SessionManager.create(workdir=str(tmp_path), agent_name="build", metadata={"goal_mode": goal})
        agent = Agent(AgentInfo(name="build", steps=6), NS(name="fixture"), session.id, str(tmp_path))
        monkeypatch.setattr(native_execution, "open_native_agent", AsyncMock(return_value=(agent, None)))
        monkeypatch.setattr(agent, "_discoverable_tool_definitions", lambda: [
            NS(name="webfetch", provider_id="tcode.builtin"), NS(name="task", provider_id="tcode.builtin"),
            NS(name=DOWNLOAD, provider_id="mcp:paper-download-mcp")])

        async def new_turn(*, run_input, **_):
            metadata = agent._next_user_message_metadata
            rows = metadata.get("goal_source_followup")
            agent.messages.append(Message(id=f"turn-{len(planned)}", role="user", content=run_input.latest_user_text(), metadata=metadata))
            if not rows:
                if case == "public_web":
                    agent.messages.append(paper_receipt("websearch", "indexed", {}, extra={"public_candidate_urls": web_candidates}))
                else:
                    agent.messages.append(paper_receipt(SEARCH, "indexed", {"ok": True, "papers": [paper]}))
            else:
                name = rows[0]["routes"][0]
                planned.append(name)
                if name == "webfetch" and case != "no_dispatch":
                    url = rows[0]["url"]
                    web_visited.append(url)
                    agent.messages.append(paper_receipt(name, f"read-{len(web_visited)}", {}, {"url": url}, attempted=True,
                                                       error=None if case == "public_web" and len(web_visited) == 2 else "HTTP 404"))
                elif name == DOWNLOAD:
                    agent.messages.append(paper_receipt(name, "pdf", {"ok": False, "error_code":
                        "permission_denied" if case == "download_denied" else "download_source_timeout"}, {"doi": DOI}, attempted=True))
                elif name == BROWSER_READ:
                    assert rows[0]["browser_url"] == checked_url
                    agent.messages.append(paper_receipt("task", "browser-result", {}, attempted=True))
            draft = Message(id=f"draft-{len(planned)}", role="assistant", content="Review of the original record.",
                            metadata={"public_web_source_missing": not planned})
            draft._goal_chat_candidate = True
            agent.messages.append(draft)
            await SessionManager.mutate(session.id, lambda s: setattr(s, "messages", list(agent.messages)))

        async def verify(*args, **kwargs):
            return (OutcomeValidationResult("pass", goal_status="SATISFIED") if BROWSER_READ in planned or web_visited == web_candidates else
                    OutcomeValidationResult("partial", unsupported_claims=["Original not observed"]))

        monkeypatch.setattr(native_execution, "run_native_turn", new_turn)
        monkeypatch.setattr("tcode_agent.guard.outcome_guard.validate_outcome", verify)
        service = goal_mode.GoalModeService()
        for _ in range(6):
            await service._round(session, goal)
            goal = goal_mode.public_goal(await SessionManager.get(session.id))
            if goal["status"] != "ready":
                break
        expected = (["webfetch"] if case in {"no_dispatch", "budget"} else
                    ["webfetch", "webfetch"] if case == "public_web" else ["webfetch", DOWNLOAD])
        assert planned == (expected + [BROWSER_READ] if case == "browser" else expected)
        assert goal["status"] == ("completed" if case in {"browser", "public_web"} else "blocked")
        if case == "public_web":
            assert web_visited == web_candidates
        assert len(goal["source_route_claims"]) == len(planned)
        assert preflight.await_count == int(case in {"browser", "address_denied"})

    asyncio.run(run())
