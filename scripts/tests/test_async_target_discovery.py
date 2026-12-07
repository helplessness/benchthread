"""Discovery lists configured targets, not preinstalled runner names."""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

from tcode_agent.server import job_protocol as gateway


def test_native_chat_describes_without_opening_files(tmp_path, monkeypatch):
    from tcode_agent.mcp import agent_integration as native, personal_binding
    from tcode_agent.mcp.manager_auto import MCPManager
    from tcode_agent.tools.base import ToolContext

    protocol = gateway.JobProtocol(tmp_path)
    entries = {}
    monkeypatch.setattr(protocol, "published_entries", lambda: entries)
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
    entries["fixture"] = {"personal_artifact_owner":["lab","alice"]}
    assert ask()["configured_servers"] == ["fixture"]
    assert ask(target_server="fixture",detail="connection")["tool_names"] == ["copy_file"]
    assert ask(target_server="fixture",target_tool="copy_file",detail="full")["input_schema"] == {"type":"object"}


def test_discovery_is_scoped_and_requires_live_tool_lookup(tmp_path, monkeypatch):
    protocol = gateway.JobProtocol(tmp_path)
    scope = {"tenant_id": "test", "user_id": "alice", "workspace_id": "ws"}
    def describe(**args):
        return asyncio.run(protocol.describe({**scope, **args}))

    assert describe()["configured_servers"] == []
    private = {"personal_artifact_owner": ["test", "bob"]}
    monkeypatch.setattr(protocol, "published_entries", lambda: {"private": private})
    monkeypatch.setattr(protocol, "static_targets", lambda: {"fixture": {"version": "v1"}})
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
