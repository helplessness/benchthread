"""Regression checks for permission, MCP admission and raw-schema boundaries.

Execution bodies and persistence are intercepted; no shell or remote request runs.
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from tcode_agent.message_context import request_denied_tools

from tcode_agent.harness.policy import ToolPolicyEngine
from tcode_agent.harness.tool_executor import AgentToolExecutor
from tcode_agent.mcp.agent_integration import MCPTool
from tcode_agent.mcp.agent_specific_mcp import AgentSpecificMCPManager
from tcode_agent.mcp.manager_auto import MCPManager
from tcode_agent.runtime.tool_arguments import validate_tool_arguments
from tcode_agent.tools.base import ToolContext
from tcode_agent.tools.registry import ToolRegistry
from tcode_agent.types import AgentInfo, ToolCall, ToolResult


@pytest.mark.anyio
async def test_goal_request_cannot_bypass_target_server_permission(monkeypatch, tmp_path):
    executor, context = executor_for_test(monkeypatch, tmp_path)
    context.extra['__goal_checkpoint__'] = lambda payload: None
    notified = []
    context.extra['__goal_authorization_blocked__'] = lambda: notified.append(True)
    tool = MCPTool('job-protocol-mcp', 'submit_job', 'submit', {'type':'object'})
    body = AsyncMock(side_effect=AssertionError('must not submit or contact MCP'))
    monkeypatch.setattr(tool, 'execute', body)
    monkeypatch.setattr(ToolRegistry, 'get', classmethod(lambda cls, name: tool))
    monkeypatch.setattr(MCPManager, 'get_tools', AsyncMock(return_value={tool.id:{'server':'job-protocol-mcp','tool':'submit_job','inputSchema':{'type':'object'}}}))
    monkeypatch.setattr(AgentSpecificMCPManager, '_filter_tools_by_agent', lambda self, info, tools: tools)
    executor.agent._always_allowed_tools.add(tool.id)
    result = await executor.execute(ToolCall(tool.id, 'new-job', {'input_config':{
        'target_server':'example-compute', 'target_tool':'calculate'}}))
    assert result.error and result.metadata.get('validation') == 'target_server_not_allowed', result
    body.assert_not_awaited()
    assert notified == []


def test_explicit_shell_ban_survives_internal_repair_and_permission_auto_allow():
    from tcode_agent.types import Message
    messages = [Message(role="user", content="不调用网页、外部 MCP、Shell 或历史记忆"),
        Message(role="user", content="[OUTCOME VALIDATION REPAIR] get evidence")]
    denied = request_denied_tools(messages)
    assert "exec" in denied
    context = ToolContext(session_id="side", message_id="m", agent="build", abort=asyncio.Event(),
        extra={"request_denied_tools": denied})
    for tool in ("exec", "bash", "process"):
        decision = ToolPolicyEngine.evaluate(tool_name=tool, context=context,
            execution_profile="standard", permission_action="allow",
            native_sandbox_tools=set(), always_allowed=True)
        assert decision.action == "deny"
        assert decision.source == "user-request-constraint"
    assert request_denied_tools([Message(role="user",content="解释 Shell 的作用，不要修改文件")]) == []


def executor_for_test(monkeypatch, tmp_path, permission="allow"):
    context = ToolContext(session_id="audit", message_id="audit", agent="build", abort=asyncio.Event(),
                          extra={"workdir": str(tmp_path), "control_workdir": str(tmp_path)})
    agent = SimpleNamespace(
        session_id="audit", workdir=str(tmp_path), agent_info=AgentInfo(name="build", permission={"*": permission}),
        _existing_session=None, _execution_profile=None, _always_allowed_tools=set(),
        _apply_plugin_before_tool_execute=AsyncMock(), _resolve_permission_action=lambda name: permission,
        _ask_tool_permission=AsyncMock(return_value=True),
        _emit_agent_hook=lambda *args: None, _current_time=lambda: 0,
    )
    executor = AgentToolExecutor(agent)
    monkeypatch.setattr(executor, "_build_tool_context", lambda call: context)
    monkeypatch.setattr(executor, "_record_tool_runtime", lambda **kwargs: None)
    monkeypatch.setattr(executor, "_append_research_tool_event", lambda **kwargs: None)
    monkeypatch.setattr(executor, "_emit_realtime_tool_progress", AsyncMock())
    monkeypatch.setattr(executor, "_finalize_and_record", AsyncMock(side_effect=lambda **kwargs: kwargs["result"]))
    monkeypatch.setenv("TCODE_SANDBOX_ENABLED", "false")
    monkeypatch.setenv("TCODE_ISOLATION_MODE", "development")
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "0")
    return executor, context


@pytest.mark.parametrize("permission", ["deny", "ask"])
def test_sandbox_never_overrides_permission(monkeypatch, tmp_path, permission):
    executor, context = executor_for_test(monkeypatch, tmp_path, permission)
    monkeypatch.setenv("TCODE_SANDBOX_ENABLED", "true")
    monkeypatch.setenv("TCODE_SANDBOX_MODE", "all")
    monkeypatch.setenv("TCODE_SANDBOX_TOOL_RUN_GROUPS", "group:all")
    monkeypatch.setenv("TCODE_SANDBOX_TOOL_ALLOW", "")
    monkeypatch.setenv("TCODE_SANDBOX_TOOL_DENY", "")
    decision = ToolPolicyEngine.evaluate(tool_name="read", context=context, execution_profile=None,
                                         permission_action=permission, native_sandbox_tools=set())
    assert decision.action == permission


RAW_SCHEMA = {
    "type": "object", "properties": {"count": {"type": "integer", "minimum": 1, "maximum": 5},
                                       "config": {"$ref": "#/$defs/Config"}},
    "required": ["count", "config"], "additionalProperties": False,
    "$defs": {"Config": {"type": "object", "properties": {"mode": {"enum": ["safe"]}},
                          "required": ["mode"], "additionalProperties": False}},
}


def test_schema_validation_never_fetches_external_references(monkeypatch):
    import urllib.request
    def forbidden(*args, **kwargs):
        pytest.fail("Schema validation attempted network access")
    monkeypatch.setattr(urllib.request, "urlopen", forbidden)
    tool = MCPTool("schema-audit", "echo", "Echo", {"type": "object", "properties": {
        "config": {"$ref": "http://127.0.0.1:12345/private-schema"}}})
    result = validate_tool_arguments(tool, {"config": {}})
    assert not result.accepted
    assert result.location == "schema"


def mcp_catalog(monkeypatch, allowed="all", schema=None, metadata=None):
    name = "mcp_safety-server_echo"
    monkeypatch.setattr(MCPManager, "get_tools", AsyncMock(return_value={name: {
        "server": "safety-server", "tool": "echo", "description": "Echo",
        "inputSchema": schema or {}, "_meta": metadata or {},
    }}))
    monkeypatch.setattr(MCPManager, "get_server_route_info", classmethod(lambda cls, name: {"user_callable": True}))
    monkeypatch.setattr(AgentSpecificMCPManager, "_configured_allowed_tools", lambda *args: allowed)
    return name


@pytest.mark.anyio
async def test_valid_mcp_reaches_body_after_final_recheck(monkeypatch, tmp_path):
    executor, _ = executor_for_test(monkeypatch, tmp_path)
    name = mcp_catalog(monkeypatch, schema=RAW_SCHEMA)
    body = AsyncMock(return_value=ToolResult(title="fixture", output="ok"))
    monkeypatch.setattr(MCPTool, "execute", body)
    result = await executor.execute(ToolCall(name, "audit", {"count": 3, "config": {"mode": "safe"}}))
    assert not result.error
    body.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["schema", "revoked"])
async def test_mcp_revalidates_tool_after_approval(monkeypatch, tmp_path, change):
    executor, _ = executor_for_test(monkeypatch, tmp_path, "ask")
    name = mcp_catalog(monkeypatch)

    async def approve(*args):
        if change == "schema":
            mcp_catalog(monkeypatch, schema=RAW_SCHEMA)
        else:
            monkeypatch.setattr(AgentSpecificMCPManager, "_configured_allowed_tools", lambda *args: [])
        return True

    executor.agent._ask_tool_permission.side_effect = approve
    body = AsyncMock(return_value=ToolResult(title="unexpected", output=""))
    monkeypatch.setattr(MCPTool, "execute", body)
    result = await executor.execute(ToolCall(name, "audit", {}))
    executor.agent._ask_tool_permission.assert_awaited_once()
    assert result.error
    body.assert_not_awaited()
