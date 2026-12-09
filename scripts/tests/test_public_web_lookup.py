import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from tcode_agent.agent.agent import Agent
from tcode_agent.providers.base import ChatResponse
from tcode_agent.runtime.public_web_lookup import needs_public_entry
from tcode_agent.session.manager import SessionManager
from tcode_agent.types import AgentInfo, ToolResult, ToolState


@pytest.mark.parametrize(("prompt", "expected"), [
    ("查一下 Widget 最新版支持哪些系统", True),
    ("Widget 的同步冲突怎么处理？以官方文档为准。", True),
    ("调研 Widget 怎样处理同步冲突。", True),
    ("帮我查一下工作区文件里写了什么。", False),
    ("Read the official documentation at https://example.com", False),
    ("只看本地文件，不要联网；总结其中的官方文档。", False),
    ("帮我安装官方文档推荐的软件", False),
    ("对照官方文档和论文，总结实验结果", False),
])
def test_public_entry_intent_is_conservative(prompt, expected):
    assert needs_public_entry(prompt) is expected


@pytest.mark.parametrize("case", ["ordinary", "goal", "empty", "denied", "render", "browser_search",
                                  "browser_search_goal", "browser_search_empty",
                                  "browser_search_restricted", "browser_search_unavailable"])
def test_search_links_gate_web_reads_in_the_native_turn(tmp_path, monkeypatch, case):
    monkeypatch.chdir(tmp_path)
    for key in ("TCODE_WORKDIR", "TCODE_CONFIG_ROOT"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    monkeypatch.setattr(SessionManager, "_sessions", {})
    monkeypatch.setattr(SessionManager, "_lock", None)
    from tcode_agent.browser.fallback import PublicBrowserRead

    preflight = AsyncMock(return_value=PublicBrowserRead("https://www.bing.com/search?q=Widget", search_engine="bing")
                         if case in {"browser_search", "browser_search_goal", "browser_search_empty",
                                     "browser_search_restricted"} else None)
    monkeypatch.setattr("tcode_agent.browser.fallback.public_browser_search", preflight)

    async def scenario():
        question = "Widget 的同步冲突怎么处理？以官方文档为准。"
        saved_goal = {"id": "fixture-goal", "objective": question}
        goal_mode = case in {"goal", "browser_search_goal"}
        session = await SessionManager.create(workdir=str(tmp_path), agent_name="build",
            metadata={"goal_mode": saved_goal} if goal_mode else {})
        agent = Agent(AgentInfo(name="build", steps=8), NS(name="fixture"), session.id, str(tmp_path))
        if goal_mode:
            agent.set_next_user_message_context(metadata={"goal_id": saved_goal["id"], "internal": True})
        engine = agent._engine
        admitted = [NS(name=n, provider_id="tcode.builtin") for n in (
            ("task", "webfetch") if case == "denied" else ("task", "webfetch", "websearch")
        )]
        monkeypatch.setattr(engine, "_safe_get_tool_definitions", AsyncMock(return_value=admitted))
        monkeypatch.setattr(agent, "_discoverable_tool_definitions", lambda: [])
        selected = "https://example.org/official"
        executed, offered = [], []

        async def model(tools, *, iteration, **_):
            names = {t.name for t in tools}
            offered.append(names)
            def call(name, key, **args):
                return {"id": key, "function": {"name": name, "arguments": args}}
            calls = None
            if iteration == 1 and case != "denied":
                calls = [call("task", "untrusted"), call("websearch", "search-1", query="Widget sync official"),
                         call("websearch", "too-early", query="Do not spend the second search before reading")]
            elif iteration == 2 and case in {"empty", "browser_search_unavailable"}:
                calls = [call("websearch", "search-2", query="Widget documentation")]
            elif iteration == 2 and case in {"ordinary", "goal", "render"}:
                calls = [call("webfetch", "guess", url="https://example.org/guess"),
                         call("webfetch", "verified-url", url=selected)]
            elif case in {"empty", "denied"} and iteration <= 4 and "task" not in executed:
                # Even if the provider emits a browser delegation after being told to stop, it must not execute.
                if iteration == (1 if case == "denied" else 3):
                    calls = [call("task", "guess-browser")]
            elif iteration == 4 and case in {"browser_search", "browser_search_goal"}:
                calls = [call("webfetch", "verified-browser-url", url=selected)]
            text = "" if calls else "说明如下。"
            return (text, calls, ChatResponse(content=text)), []

        async def execute(call, **_):
            executed.append(call.tool_name)
            call.state = ToolState.COMPLETED
            if call.tool_name == "websearch":
                return ToolResult("Search", "Search result only",
                                  metadata={"public_candidate_urls": [] if case == "empty" or case.startswith("browser_search") else [selected]})
            if call.tool_name == "task" and case.startswith("browser_search"):
                from tcode_agent.browser.fallback import desktop_public_read
                read = desktop_public_read.get()
                assert read.search_engine == "bing"
                read.candidate_urls = (selected,) if case in {"browser_search", "browser_search_goal"} else ()
                read.restricted = case == "browser_search_restricted"
                return ToolResult("Browser search", "Candidates only")
            if call.tool_name == "task" and case == "render":
                from tcode_agent.browser.fallback import desktop_public_read
                read = desktop_public_read.get()
                assert read.url == selected
                read.read_succeeded = True
                return ToolResult("Browser read", "Rendered source")
            assert call.tool_name == "webfetch" and call.arguments["url"] == selected
            if case == "render":
                call.state, call.error = ToolState.ERROR, "Rendering required"
                return ToolResult("Page", "", error=call.error, metadata={"desktop_browser_render_required": True})
            return ToolResult("Page", "Actual document body")

        monkeypatch.setattr(engine, "_call_llm_with_guidance_race", model)
        monkeypatch.setattr(engine, "_execute_turn_tool", execute)
        await engine.run("Internal goal execution instructions" if goal_mode else question)
        assert offered[0] == (set() if case == "denied" else {"websearch"})
        assert executed == {
            "ordinary": ["websearch", "webfetch"], "goal": ["websearch", "webfetch"],
            "render": ["websearch", "webfetch", "task"], "empty": ["websearch", "websearch"], "denied": [],
            "browser_search": ["websearch", "task", "webfetch"],
            "browser_search_goal": ["websearch", "task", "webfetch"],
            "browser_search_empty": ["websearch", "task"],
            "browser_search_restricted": ["websearch", "task"],
            "browser_search_unavailable": ["websearch", "websearch"],
        }[case]
        assert ("正在用浏览器读取网页" in " ".join(m.content for m in agent.messages)) is (case == "render")
        if case in {"empty", "denied"}:
            assert "未核对到可读取的公开来源" in agent.messages[-1].content
            assert agent.messages[-1].metadata["public_web_source_missing"] is True
        if case.startswith("browser_search"):
            assert preflight.await_count == 1
            first_query = "Widget documentation" if case == "browser_search_unavailable" else "Widget sync official"
            preflight.assert_awaited_once_with(first_query)
            assert any("正在用浏览器搜索公开来源" in m.content for m in agent.messages) == ("task" in executed)
        elif case in {"ordinary", "goal", "render", "denied"}:
            preflight.assert_not_awaited()

    asyncio.run(scenario())


def test_only_dns_preflights_public_engines_and_rejects_private_query(monkeypatch):
    from tcode_agent.browser.fallback import public_browser_search

    async def scenario():
        loop = asyncio.get_running_loop()
        resolve = AsyncMock(side_effect=lambda host, *a, **k: [
            (0, 0, 0, "", ("2001:2::1" if host == "www.bing.com" else "93.184.216.34", 443)),
        ])
        monkeypatch.setattr(loop, "getaddrinfo", resolve)
        assert await public_browser_search("internal token=secret") is None
        resolve.assert_not_awaited()
        fallback = await public_browser_search("Widget official docs")
        assert fallback.search_engine == "duckduckgo"
        assert resolve.await_count == 2

    asyncio.run(scenario())
