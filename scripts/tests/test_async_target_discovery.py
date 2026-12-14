"""Discovery lists configured targets, not preinstalled runner names."""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

from tcode_agent.server import job_protocol as gateway


def test_catalog_scopes_same_named_mcp_tools_before_pagination(monkeypatch):
    from tcode_agent.tools.base import ToolContext
    from tcode_agent.tools.builtin import capability_catalog as catalog

    rows = {f"mcp_{server}_lookup": {"server": server, "tool": "lookup", "description":"Find references"}
            for server in ("alpha", "beta", "private")}
    monkeypatch.setattr(catalog.MCPManager, "is_initialized", lambda: True)
    monkeypatch.setattr(catalog.MCPManager, "get_tools", AsyncMock(return_value=rows))
    monkeypatch.setattr(catalog.MCPManager, "get_status", AsyncMock(return_value={
        server: SimpleNamespace(status="connected") for server in ("alpha", "beta", "private")
    }))
    monkeypatch.setattr(catalog.MCPManager, "get_server_route_info", lambda _: {"user_callable": True})
    monkeypatch.setattr(catalog.BuiltinAgents, "get", lambda _: SimpleNamespace(name="build"))
    monkeypatch.setattr(catalog.AgentSpecificMCPManager, "_filter_tools_by_agent",
                        lambda _, agent, tools: [tool for tool in tools if tool.id != "mcp_private_lookup"])
    def no_global_status(_):
        raise AssertionError("scoped miss must not use global status")
    ctx = ToolContext("fixture", "fixture", "build", None, extra={
        "__tool_discovery_status__": no_global_status,
    })

    def run(**params):
        return asyncio.run(catalog.CapabilityCatalogTool().execute({"kinds":["mcp"], **params}, ctx)).metadata

    assert run(action="search", query="lookup")["total"] == 2
    result = run(action="search", query="lookup", source="mcp:beta", limit=1)
    assert [item["id"] for item in result["items"]] == ["mcp_beta_lookup"]
    assert result["scope"]["source"] == "mcp:beta" and not result["has_more"]
    assert run(action="list", source="mcp:alpha")["items"][0]["id"] == "mcp_alpha_lookup"
    for source in ("mcp:private", "mcp:missing", "mcp:bet"):
        assert run(action="search", name="lookup", source=source)["items"] == []
    assert asyncio.run(catalog.CapabilityCatalogTool().execute(
        {"action":"search", "name":"lookup", "source":"mcp:missing"}, ctx
    )).metadata["total"] == 0


def test_catalog_reports_weak_and_empty_then_activates_exact_tool():
    from tcode_agent.agent.agent import Agent
    from tcode_agent.tools.base import ToolContext
    from tcode_agent.tools.builtin.capability_catalog import CapabilityCatalogTool

    tools = [
        SimpleNamespace(name="assay_compare", description="Compare assay conditions across reports"),
        SimpleNamespace(name="report_writer", description="Write a report 生成实验报告"),
        SimpleNamespace(name="citation_check", description="Check citations against source evidence"),
    ]
    agent = SimpleNamespace(_discoverable_tool_definitions=lambda: tools)
    agent._update_discovered_tools = Agent._update_discovered_tools.__get__(agent)
    activate = Agent._activate_discovered_tools.__get__(agent)
    catalog = CapabilityCatalogTool()

    async def run():
        for first, retry, expected, quality in [
            ("核对实验设计", "assay conditions", "assay_compare", "weak_match"),
            ("对照报告的测试规程", "assay conditions", "assay_compare", "weak_match"),
            ("validate the attributions", "check citations", "citation_check", "no_match"),
        ]:
            ctx = ToolContext("fixture", "fixture", "build", None, extra={
                "__tool_discovery_catalog__": lambda: tools,
                "__tool_discovery_activate__": activate,
            })
            async def search(query):
                return (await catalog.execute({"action":"search","query":query,"kinds":["tools"]},ctx)).metadata
            initial = await search(first)
            assert initial["match_quality"] == quality
            assert "retry once" in initial["search_hint"]
            assert all(row["id"] != expected for row in initial["items"])
            result = await search(retry)
            assert "match_quality" not in result and result["items"][0]["id"] == expected
            selected = await catalog.execute(result["items"][0]["activate_via"]["arguments"], ctx)
            assert selected.metadata["activated"] == [expected]
            assert selected.metadata["effective_on"] == "next_model_call"
        exact = await search("citation_check")
        assert exact["items"][0]["id"] == "citation_check" and "match_quality" not in exact
        for query in ("核对实验条件", "对照报告测量口径", "measurement methodology verify"):
            match = await search(query)
            assert match["items"][0]["id"] == "assay_compare" and "match_quality" not in match

    asyncio.run(run())


def test_native_chat_describes_without_opening_files(tmp_path, monkeypatch):
    from tcode_agent.mcp import agent_integration as native, personal_binding
    from tcode_agent.mcp.manager_auto import MCPManager
    from tcode_agent.tools.base import ToolContext

    protocol = gateway.JobProtocol(tmp_path)
    entries = {}
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    monkeypatch.setattr(protocol, "configured_entries", lambda: entries)
    declaration = {"server":"fixture", "version":"v1", "tools":[{
        "name":"copy_file", "inputSchema":{"type":"object"}, "files":[],
        "output":{"contract":"json"}}]}
    published = AsyncMock(return_value=declaration)
    monkeypatch.setattr(protocol, "published_target", published)
    def no_files(*args):
        raise AssertionError("a description must not resolve file credentials or upload")
    monkeypatch.setattr(personal_binding, "async_file_endpoint", no_files)
    ctx = ToolContext(session_id="test", message_id="test", agent="build", abort=None,
        extra={"workdir":str(tmp_path), "tenant_id":"lab", "user_id":"alice", "workspace_id":"ws"})
    answers = []
    async def call(server, method, args, **kwargs):
        assert (server, method) == ("job-protocol-mcp","describe_target_tool")
        query = args["input"]
        assert (query["tenant_id"],query["user_id"]) == ("lab","alice")
        answers.append(await protocol.describe(query))
        return {"structuredContent":answers[-1]}
    monkeypatch.setattr(MCPManager, "is_initialized", lambda: True)
    monkeypatch.setattr(MCPManager, "call_tool", call)
    monkeypatch.setattr(native, "_check_human_review_required", AsyncMock(return_value={}))
    tool = native.MCPTool("job-protocol-mcp", "describe_target_tool", "", {"type":"object"})
    def ask(**query):
        result = asyncio.run(tool.execute({"input":query},ctx))
        assert not result.error, result.error
        return answers[-1]
    assert ask()["configured_servers"] == []
    entries["fixture"] = {
        "invocation_mode": "async", "personal_artifact_id": "files",
        "personal_artifact_owner": ["lab", "alice"],
    }
    assert ask()["configured_servers"] == ["fixture"]
    assert ask(target_server="fixture",detail="connection")["tool_names"] == ["copy_file"]
    assert ask(target_server="fixture",target_tool="copy_file",detail="full")["input_schema"] == {"type":"object"}


def test_discovery_is_scoped_and_requires_live_tool_lookup(tmp_path, monkeypatch):
    protocol = gateway.JobProtocol(tmp_path)
    scope = {"tenant_id": "test", "user_id": "alice", "workspace_id": "ws"}
    def describe(**args):
        return asyncio.run(protocol.describe({**scope, **args}))

    assert describe()["configured_servers"] == []
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    fixture = {"invocation_mode": "async", "url": "http://127.0.0.1:30871/mcp"}
    private = {**fixture, "personal_artifact_id": "files", "personal_artifact_owner": ["test", "bob"]}
    monkeypatch.setattr(protocol, "configured_entries", lambda: {"fixture": fixture, "private": private})
    assert describe()["configured_servers"] == ["fixture"]
    assert describe(user_id="bob")["configured_servers"] == ["fixture", "private"]

    @asynccontextmanager
    async def client(target):
        async def list_tools():
            return [SimpleNamespace(name="echo_fixture"),
                    SimpleNamespace(name="viewer_only", meta={"ui": {"visibility": ["app"]}})]
        yield SimpleNamespace(list_tools=list_tools)

    monkeypatch.setattr(gateway, "_client", client)
    assert describe(target_server="fixture", detail="connection")["tool_names"] == ["echo_fixture"]
    assert describe(target_server="absent", detail="connection")["ok"] is False


def test_discovery_reads_each_config_once_and_reloads_after_change(tmp_path, monkeypatch):
    import json

    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    base = tmp_path / "base.json"
    extra = tmp_path / "extra.json"
    fixture = {"invocation_mode": "async", "url": "http://127.0.0.1:30871/mcp"}
    base.write_text(json.dumps({"fixture": fixture}))
    private = {**fixture, "personal_artifact_id": "files", "personal_artifact_owner": ["test", "alice"]}
    extra.write_text(json.dumps({"fixture": {**fixture, "enabled": False}, "private": private}))
    protocol = gateway.JobProtocol(tmp_path, config_paths=(base, extra))
    paths = []
    read_config = gateway.read_config

    def read(path):
        paths.append(path)
        return read_config(path)

    monkeypatch.setattr(gateway, "read_config", read)
    query = {"tenant_id": "test", "user_id": "alice", "workspace_id": "ws"}
    result = asyncio.run(protocol.describe(query))
    assert paths == [base, extra]
    assert result["configured_servers"] == ["fixture", "private"]

    extra.write_text(json.dumps({"private": {**private, "personal_artifact_owner": ["test", "bob"]}}))
    paths.clear()
    result = asyncio.run(protocol.describe(query))
    assert paths == [base, extra]
    assert result["configured_servers"] == ["fixture"]


def test_normal_mcp_search_hides_disconnected_tool(monkeypatch):
    from tcode_agent.tools.builtin import capability_catalog as catalog
    manager = catalog.MCPManager
    status = {"fixture": SimpleNamespace(status="failed")}
    tool_id = "mcp_fixture_echo"
    monkeypatch.setattr(manager, "is_initialized", lambda: True)
    monkeypatch.setattr(manager, "get_status", AsyncMock(return_value=status))
    monkeypatch.setattr(manager, "get_tools", AsyncMock(return_value={
        tool_id: {"server": "fixture", "tool": "echo"}}))
    monkeypatch.setattr(manager, "get_server_route_info", lambda _: {"user_callable": True})
    monkeypatch.setattr(catalog.BuiltinAgents, "get", lambda _: SimpleNamespace(name="build"))
    monkeypatch.setattr(catalog.AgentSpecificMCPManager, "_configured_allowed_tools", lambda *_: "all")
    context = SimpleNamespace(agent="build", extra={})
    search = catalog.CapabilityCatalogTool()._mcp
    assert asyncio.run(search(context, "compact", False)) == []
    row, = asyncio.run(search(context, "compact", True))
    assert not row["available"] and row["execution_route"] == "direct"
    status["fixture"].status = "connected"
    assert asyncio.run(search(context, "compact", False))[0]["available"]


def test_catalog_pages_keep_skill_discovery_parseable(monkeypatch):
    import json

    from tcode_agent.tools.base import ToolContext
    from tcode_agent.tools.builtin.capability_catalog import CapabilityCatalogTool

    skills = [
        {"kind": "skill", "id": f"example-{i:02}", "name": f"example-{i:02}",
         "summary": "unrelated description " * 35}
        for i in range(29)
    ]
    skills.append({"kind": "skill", "id": "primer-design", "name": "primer-design",
                   "summary": "引物设计", "call_via": {"tool": "skill", "arguments": {"name": "primer-design"}}})
    monkeypatch.setattr(CapabilityCatalogTool, "_skills", AsyncMock(return_value=skills))
    context = ToolContext("fixture", "fixture", "build", None, extra={})

    async def run():
        catalog = CapabilityCatalogTool()
        args = {"kinds": ["skills"], "limit": 30}
        offset = 0
        seen = []
        while True:
            result = await catalog.execute({**args, "action": "list", "offset": offset}, context)
            assert len(result.output) <= 8_000
            page = json.loads(result.output)
            seen.extend(item["name"] for item in page["items"])
            if not page["has_more"]:
                break
            assert page["next_offset"] > offset
            offset = page["next_offset"]
        assert seen == [skill["name"] for skill in skills]
        result = await catalog.execute({**args, "action": "search", "query": "引物设计"}, context)
        assert json.loads(result.output)["items"][0]["call_via"]["arguments"]["name"] == "primer-design"

    asyncio.run(run())


def test_duplicate_python_retry_counts_failures_since_last_successful_script_edit():
    from tcode_agent.harness.engine import AgentHarnessEngine
    from tcode_agent.types import ToolCall, ToolState

    engine = object.__new__(AgentHarnessEngine)
    engine.agent = SimpleNamespace(messages=[])
    retry = ToolCall("exec", "retry", {"command": "python3 ./work/runner.py"})
    failure = ToolCall("exec", "first", retry.arguments, state=ToolState.ERROR)

    def record(call):
        engine.agent.messages.append(SimpleNamespace(role="tool", tool_calls=[call]))

    record(failure)
    record(ToolCall("edit", "other", {"filePath": "other.py"}, state=ToolState.COMPLETED))
    record(ToolCall("edit", "failed", {"filePath": "work/runner.py"}, state=ToolState.ERROR))
    assert engine._matching_failed_tool_calls(retry, turn_start_index=0) == [failure]
    record(ToolCall("edit", "fix", {"filePath": "./work/runner.py"}, state=ToolState.COMPLETED))
    assert not engine._matching_failed_tool_calls(retry, turn_start_index=0)
    record(retry_after_edit := ToolCall("exec", "second", retry.arguments, state=ToolState.ERROR))
    assert engine._matching_failed_tool_calls(retry, turn_start_index=0) == [retry_after_edit]
