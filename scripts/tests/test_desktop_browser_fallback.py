import asyncio
import socket
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from tcode_agent.agent.agent import Agent
from tcode_agent.browser.fallback import PublicBrowserRead, desktop_public_read, public_browser_task_args, requires_rendering
from tcode_agent.providers.base import ChatResponse
from tcode_agent.session.manager import SessionManager
from tcode_agent.tools.builtin.goal_checkpoint import goal_checkpoint_active
from tcode_agent.types import AgentInfo, ToolResult, ToolState


@pytest.mark.parametrize(("url", "html", "expected"), [
    ("https://example.org/app", "<noscript>Please enable JavaScript</noscript>", True),
    ("https://example.org/app", "<input type=password>Please enable JavaScript", False),
    ("https://example.org/app", "Please enable JavaScript and verify you are human", False),
    ("https://example.org/app", "Please enable JavaScript. Subscribe to read.", False),
    ("https://example.org/item.pdf", "Please enable JavaScript", False),
    ("https://example.org/app?token=fixture", "Please enable JavaScript", False),
])
def test_webfetch_only_requests_rendering_for_public_html_shell(url, html, expected):
    assert requires_rendering(url, html, html) is expected


def test_webfetch_reports_denied_dns_as_an_unavailable_route_without_browser_retry(monkeypatch):
    from tcode_agent.tools.base import ToolContext
    from tcode_agent.tools.builtin.webfetch import WebFetchTool

    async def scenario():
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "getaddrinfo", AsyncMock(return_value=[
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:2::10", 443, 0, 0)),
        ]))
        context = ToolContext(session_id="fixture", message_id="message", agent="build", abort=None)
        result = await WebFetchTool().execute({"url": "https://example.org/search?q=railway"}, context)
        assert result.error and result.metadata["source_route_unavailable"] and result.metadata["source_address_denied"]
        assert not result.metadata.get("desktop_browser_transport_unavailable")

    asyncio.run(scenario())


def test_browser_fallback_reuses_the_agent_gate_and_never_replays(monkeypatch):
    from tcode_agent.tools.base import ToolContext
    from tcode_agent.tools.builtin.browser import BrowserTool

    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    route = PublicBrowserRead("https://example.org/app")
    run = AsyncMock(return_value=ToolResult("Blocked", "", metadata={"error_code": "browser_login_required"}))
    monkeypatch.setattr("tcode_agent.browser.desktop.execute_desktop_browser", run)

    async def scenario():
        token = desktop_public_read.set(route)
        try:
            tool = BrowserTool()
            context = ToolContext(session_id="fixture", message_id="message", agent="build", abort=None)
            args = {"action": "open", "url": route.url}
            assert (await tool.execute(args, context)).error
            run.assert_not_awaited()
            context.agent = "browser"
            assert (await tool.execute(dict(args, url="https://example.org/other"), context)).error
            await tool.execute(args, context)
            assert route.restricted
            assert (await tool.execute(args, context)).error
            run.assert_awaited_once_with(dict(args, public_read_fallback=True), context)
        finally:
            desktop_public_read.reset(token)

    asyncio.run(scenario())


def test_goal_policy_only_exempts_the_host_scoped_read(tmp_path, monkeypatch):
    from tcode_agent.harness.policy import ToolPolicyEngine

    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    monkeypatch.setenv("TCODE_DESKTOP_BROWSER_READY", "1")
    context = NS(agent="browser", extra={"workdir": str(tmp_path), "__goal_checkpoint__": lambda: None})
    scope = PublicBrowserRead("https://example.org/app")
    task = public_browser_task_args()
    read = {"action": "open", "url": scope.url}

    def decide(tool, args, permission="allow"):
        return ToolPolicyEngine.evaluate(tool_name=tool, tool_arguments=args, context=context,
                                         execution_profile=None, permission_action=permission, native_sandbox_tools=set())

    assert decide("task", task).source == "goal-authorization"
    assert decide("browser", read).source == "goal-authorization"
    token = desktop_public_read.set(scope)
    try:
        assert decide("task", task).allowed
        assert decide("browser", read).allowed
        assert decide("task", {**task, "allowed_tools": ["browser", "bash"]}).source == "goal-authorization"
        assert decide("browser", {**read, "url": "https://example.org/other"}).source == "goal-authorization"
        assert decide("browser", {**read, "action": "click"}).source == "goal-authorization"
        assert decide("browser", read, "deny").source == "permission"
        assert decide("browser", read, "ask").action == "ask"
        scope.attempted = True
        assert decide("browser", read).source == "goal-authorization"
    finally:
        desktop_public_read.reset(token)


@pytest.mark.parametrize("case", ["eligible", "goal", "not_admitted", "network_error", "restricted", "budget",
                                   "transport_followup", "transport_unverified", "transport_api", "transport_opt_out", "transport_offline",
                                   "followup_uses_second_candidate", "paper_browser", "requested_browser", "requested_denied",
                                   "requested_untrusted", "requested_general", "requested_repeat", "requested_supplied",
                                   "requested_supplied_untrusted"])
def test_native_turn_delegates_a_public_read_at_most_once(tmp_path, monkeypatch, case):
    monkeypatch.chdir(tmp_path)
    for key in ("TCODE_WORKDIR", "TCODE_CONFIG_ROOT"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    if case.startswith("requested_"):
        monkeypatch.setattr("tcode_agent.browser.fallback.public_browser_endpoint", AsyncMock(return_value=True))
    monkeypatch.setattr(SessionManager, "_sessions", {})
    monkeypatch.setattr(SessionManager, "_lock", None)

    async def scenario():
        session = await SessionManager.create(workdir=str(tmp_path), agent_name="build")
        agent = Agent(AgentInfo(name="build", steps=2 if case == "budget" else 6),
                      NS(name="fixture"), session.id, str(tmp_path))
        harness = agent._engine
        names = ["webfetch"] if case == "not_admitted" else ["webfetch", "task"]
        monkeypatch.setattr(harness, "_safe_get_tool_definitions", AsyncMock(
            return_value=[NS(name=n, provider_id="tcode.builtin") for n in names]))
        monkeypatch.setattr(agent, "_discoverable_tool_definitions", lambda: [
            NS(name=n, provider_id="tcode.builtin") for n in names if case.startswith(("transport_", "followup_", "paper_"))])
        ran = []
        fetched = []
        url = "https://example.org/api/records" if case == "transport_api" else "https://example.org/app"
        source_policy = None
        if case.startswith('requested_supplied'):
            supplied = url if case == 'requested_supplied' else 'https://example.org/other'
            await SessionManager.mutate(session.id, lambda s: s.metadata.update(goal_mode={
                'id': 'browser-goal', 'objective': f'Read this exact page: {supplied}'}))
            agent.set_next_user_message_context(metadata={'goal_id': 'browser-goal'})
            source_policy = {'source_policy': {'scope': 'supplied_only'}}
        if case.startswith("transport_") and case != "transport_unverified":
            agent.set_next_user_message_context(metadata={"goal_source_followup": [
                {"url": url, "doi": "", "routes": ["webfetch"]}]})
        if case == "followup_uses_second_candidate":
            agent.set_next_user_message_context(metadata={"goal_source_followup": [
                {"url": url, "doi": "", "routes": ["webfetch"]},
                {"url": "https://example.org/independent", "doi": "", "routes": ["webfetch"]}]})
        if case == "paper_browser":
            agent.set_next_user_message_context(metadata={"goal_source_followup": [
                {"url": url, "browser_url": url, "doi": "10.5555/fixture", "routes": ["browser_read"]}]})

        async def model(tools, *, iteration, **_):
            if case.startswith("requested_") and (iteration == 2 or case == 'requested_repeat' and iteration == 3):
                target = "https://example.org/not-observed" if case == "requested_untrusted" else url
                calls = [{"id": "browser-request", "function": {"name": "task", "arguments": {
                    "subagent_type": "general" if case == "requested_general" else "agent-browser",
                    "description": "Read documentation", "prompt": f"Open {target} and read it.",
                    "goal": "Read and report", "deliverable": "Page title", "stop_when": "Once the page is observed"}}}]
                return ("", calls, ChatResponse(content="")), []
            if iteration in ({1} if case.startswith("requested_") else {1, 3}) and tools:
                calls = [{"id": f"fetch-{iteration}", "function": {"name": "webfetch", "arguments": {"url": url}}}]
                return ("", calls, ChatResponse(content="")), []
            text = "Only the observed material was used."
            return (text, None, ChatResponse(content=text)), []

        async def execute(call, **_):
            ran.append(call.tool_name)
            if call.tool_name == "task":
                if case in {"requested_untrusted", "requested_general", "requested_supplied_untrusted"}:
                    assert desktop_public_read.get() is None  # Still subject to ordinary delegation gate.
                    call.state = ToolState.ERROR
                    return ToolResult(title="Denied", output="", error="Goal delegation not authorized")
                assert call.arguments["subagent_type"] == "agent-browser"
                assert call.arguments["allowed_tools"] == ["browser"]
                assert desktop_public_read.get().url == url
                desktop_public_read.get().restricted = case == "restricted"
                if case in {"paper_browser", "requested_browser", "requested_repeat", "requested_supplied"}:
                    desktop_public_read.get().evidence = {"url": url, "title": "Public archive", "text": "Observed public record."}
                call.state = ToolState.COMPLETED
                return ToolResult(title="Page", output="Observed text")
            fetched.append(call.arguments["url"])
            if case == "followup_uses_second_candidate":
                call.state = ToolState.COMPLETED
                return (ToolResult(title="Archive", output="Observed text") if len(fetched) == 2 else
                        ToolResult(title="Archive", output="Not found", metadata={"structuredContent": {"ok": False}}))
            call.state, call.error = ToolState.ERROR, "Page unavailable"
            metadata = ({"desktop_browser_transport_unavailable": True} if case.startswith("transport_") else
                        {"source_address_denied": True, "source_route_unavailable": True} if case == "requested_denied" else
                        {} if case == "network_error" or case.startswith("requested_") else {"desktop_browser_render_required": True})
            return ToolResult(title="Fetch", output="", error=call.error, metadata=metadata)

        monkeypatch.setattr(harness, "_call_llm_with_guidance_race", model)
        monkeypatch.setattr(harness, "_execute_turn_tool", execute)
        token = goal_checkpoint_active.set(case == "goal" or case.startswith("requested_"))
        try:
            await harness.run({"transport_opt_out": "查阅公共文档，别用浏览器。",
                               "transport_offline": "只使用我上传的资料。"}.get(case, "Read the public documentation page."),
                              outcome_contract=source_policy)
        finally:
            goal_checkpoint_active.reset(token)
        assert desktop_public_read.get() is None
        scoped = case in {"eligible", "goal", "restricted", "transport_followup", "paper_browser", "requested_browser", "requested_repeat", "requested_supplied"}
        assert ran.count("task") == int(scoped or case in {"requested_untrusted", "requested_general", "requested_supplied_untrusted"})
        assert any("正在用浏览器读取" in message.content for message in agent.messages) == scoped
        if case == 'requested_denied':
            assert any('没有打开浏览器' in (m.content or '') for m in agent.messages)
        if case == 'requested_repeat':
            assert any('不重复打开' in (m.content or '') for m in agent.messages)
        if case == "restricted":
            assert ran == ["webfetch", "task"]
        if case == "followup_uses_second_candidate":
            assert fetched == [url, "https://example.org/independent"]
        if case in {"paper_browser", "requested_browser"}:
            assert ran == (["task"] if case == "paper_browser" else ["webfetch", "task"])
            receipt = next(c for m in agent.messages if m.role == "tool" for c in m.tool_calls if c.tool_name == "task")
            assert receipt.metadata["public_browser_evidence"]["text"] == "Observed public record."

    asyncio.run(scenario())
