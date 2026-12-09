"""Regression checks for permission, MCP admission and raw-schema boundaries.

Execution bodies and persistence are intercepted; no shell or remote request runs.
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from tcode_agent.message_context import request_denied_tools

from tcode_agent.agent.agent import Agent
from tcode_agent.harness.policy import ToolPolicyEngine
from tcode_agent.harness.tool_executor import AgentToolExecutor
from tcode_agent.mcp.agent_integration import MCPTool
from tcode_agent.mcp.agent_specific_mcp import AgentSpecificMCPManager
from tcode_agent.mcp.manager_auto import MCPManager
from tcode_agent.runtime.tool_arguments import validate_tool_arguments
from tcode_agent.tools.base import ToolContext
from tcode_agent.tools.builtin.read import ReadTool
from tcode_agent.tools.registry import ToolRegistry
from tcode_agent.types import AgentInfo, ToolCall, ToolResult


def test_read_review_is_opt_in_and_preserves_denial(monkeypatch):
    agent = Agent.__new__(Agent)
    monkeypatch.setattr(agent, '_resolve_permission_action_base', lambda *args: 'allow')
    assert agent._resolve_permission_action('read', ['/workspace/a']) == 'allow'
    agent._review_read_permissions = True
    assert agent._resolve_permission_action('read', ['/workspace/a']) == 'ask'
    assert agent._resolve_permission_action('artifact_query') == 'allow'
    monkeypatch.setattr(agent, '_resolve_permission_action_base', lambda *args: 'deny')
    assert agent._resolve_permission_action('read') == 'deny'


def test_read_review_does_not_reuse_remembered_grants(monkeypatch):
    agent = Agent.__new__(Agent)
    agent._review_read_permissions = True
    agent._always_allowed_tools = {'read'}
    monkeypatch.setattr(agent, '_permission_patterns_always_allowed', lambda *args: True)
    monkeypatch.setattr(agent, '_resolve_permission_action_base', lambda *args: 'allow')
    prompt = AsyncMock(return_value='reject')
    monkeypatch.setattr(agent, '_request_permission_decision', prompt)
    assert asyncio.run(agent._ask_permission_from_context('read', ['/workspace/a'])) is False
    prompt.assert_awaited_once()


@pytest.mark.parametrize('name', ['mcp_job-protocol-mcp_submit_job', 'exec', 'process', 'skill_run', 'skill_install', 'browser', 'computer', 'task', 'workflow_run'])
def test_goal_new_execution_is_not_authorized_by_remembered_allow(monkeypatch, tmp_path, name):
    _, context = executor_for_test(monkeypatch, tmp_path)
    context.extra['__goal_checkpoint__'] = lambda payload: None
    decision = ToolPolicyEngine.evaluate(tool_name=name, context=context, execution_profile=None,
        permission_action='allow', always_allowed=True, native_sandbox_tools=set())
    assert decision.action == 'deny'
    assert decision.metadata['goal_action_confirmation_required']
    context.extra.pop('__goal_checkpoint__')
    ordinary = ToolPolicyEngine.evaluate(tool_name=name, context=context, execution_profile=None,
        permission_action='allow', always_allowed=True, native_sandbox_tools=set())
    assert ordinary.action == 'allow'


@pytest.mark.parametrize('name', ['read', 'artifact_query', 'capability_catalog', 'workflow_list_templates', 'skill', 'skill_source', 'execute_code',
    'mcp_job-protocol-mcp_get_job_status', 'mcp_job-protocol-mcp_collect_job_result'])
def test_goal_keeps_existing_result_and_discovery_tools(monkeypatch, tmp_path, name):
    _, context = executor_for_test(monkeypatch, tmp_path)
    context.extra['__goal_checkpoint__'] = lambda payload: None
    decision = ToolPolicyEngine.evaluate(tool_name=name, context=context, execution_profile=None,
        permission_action='allow', native_sandbox_tools=set())
    assert decision.action == 'allow'
    denied = ToolPolicyEngine.evaluate(tool_name=name, context=context, execution_profile=None,
        permission_action='deny', native_sandbox_tools=set())
    assert denied.action == 'deny' and denied.source == 'permission'


@pytest.mark.parametrize('action', ['list', 'status', 'output', 'wait', ' STATUS ', 'terminate', 'start', '', None])
def test_goal_only_allows_existing_process_observation(monkeypatch, tmp_path, action):
    _, context = executor_for_test(monkeypatch, tmp_path)
    context.extra['__goal_checkpoint__'] = lambda payload: None
    for permission in ('allow', 'ask', 'deny'):
        decision = ToolPolicyEngine.evaluate(tool_name='process', tool_arguments={'action':action},
            context=context, execution_profile=None, permission_action=permission, native_sandbox_tools=set())
        expected = permission if str(action or '').strip().lower() in {'list', 'status', 'output', 'wait'} else 'deny'
        assert decision.action == expected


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


def test_goal_compute_entry_only_allows_review_staging_not_permission_denial(monkeypatch, tmp_path):
    _, context = executor_for_test(monkeypatch, tmp_path)
    context.extra['__goal_checkpoint__'] = lambda p: None
    tool = MCPTool('job-protocol-mcp', 'submit_job', 'submit', {})
    for permission in ('allow', 'ask', 'deny'):
        result = ToolPolicyEngine.evaluate(tool_name=tool.id, resolved_tool=tool, context=context,
            execution_profile=None, permission_action=permission, native_sandbox_tools=set())
        assert result.action == ('deny' if permission == 'deny' else 'allow')
        assert result.source == ('permission' if permission == 'deny' else 'goal-review-request')


def test_goal_routes_use_resolved_catalog_identity_not_mcp_name_guessing(monkeypatch, tmp_path):
    _, context = executor_for_test(monkeypatch, tmp_path)
    context.extra.update(__goal_checkpoint__=lambda p: None, route_symphony_on_mcp_tool=False)
    tool = MCPTool('example-compute', 'calculate', 'compute', {'type':'object'})
    monkeypatch.setattr(MCPManager, 'get_server_route_info', lambda server: {'route_mode':'job_protocol'})
    decision = ToolPolicyEngine.evaluate(tool_name=tool.id, resolved_tool=tool, context=context,
        execution_profile=None, permission_action='allow', always_allowed=True, native_sandbox_tools=set())
    assert decision.action == 'deny' and decision.metadata['goal_action_confirmation_required']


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
def test_llm_transport_envelope_is_unwrapped_only_when_schema_valid(monkeypatch):
    import json
    tool = MCPTool("schema-audit", "calculate", "Calculate", RAW_SCHEMA)
    monkeypatch.setattr(ToolRegistry, "get", classmethod(lambda cls, name: tool))
    agent = Agent.__new__(Agent)
    valid = {"count": 3, "config": {"mode": "safe"}}
    wrapped = {"arguments": json.dumps(valid)}
    call = agent._parse_tool_call({"id": "m", "function": {"name": "test", "arguments": wrapped}})
    assert call.arguments == valid
    assert call.metadata["argument_transport_envelope"] == wrapped
    invalid = {"arguments": json.dumps({"count": 0})}
    call = agent._parse_tool_call({"function": {"name": "test", "arguments": invalid}})
    assert call.arguments == invalid
    assert not validate_tool_arguments(tool, call.arguments).accepted
    tool._input_schema = {"type": "object", "properties": {"arguments": {"type": "string"}}, "required": ["arguments"]}
    call = agent._parse_tool_call({"function": {"name": "test", "arguments": wrapped}})
    assert call.arguments == wrapped  # A real parameter called arguments stays intact.


def test_catalog_does_not_silently_default_wrapped_arguments(monkeypatch):
    import json
    from tcode_agent.tools.builtin.capability_catalog import CapabilityCatalogTool
    tool = CapabilityCatalogTool()
    monkeypatch.setattr(ToolRegistry, "get", classmethod(lambda cls, name: tool))
    wrapped = {"arguments": json.dumps({"action": "search", "query": "workflow_run", "kinds": ["tools"]})}
    assert not validate_tool_arguments(tool, wrapped).accepted
    call = Agent.__new__(Agent)._parse_tool_call({"function": {"name": tool.id, "arguments": wrapped}})
    assert call.arguments == json.loads(wrapped["arguments"])
    malformed = {"arguments": "invalid JSON"}
    call = Agent.__new__(Agent)._parse_tool_call({"function": {"name": tool.id, "arguments": malformed}})
    assert not validate_tool_arguments(tool, call.arguments).accepted


def test_optional_tool_schema_does_not_execute_envelope_as_defaults(monkeypatch):
    import json
    from tcode_agent.tools.builtin.workflow_run import WorkflowRunTool
    tool = WorkflowRunTool()
    monkeypatch.setattr(ToolRegistry, "get", classmethod(lambda cls, name: tool))
    agent = Agent.__new__(Agent)
    valid = {"template_key": "workflow_smoke_test", "continue_existing": False}
    call = agent._parse_tool_call({"function": {"name": tool.id, "arguments": {"arguments": json.dumps(valid)}}})
    assert call.arguments == valid
    call = agent._parse_tool_call({"function": {"name": tool.id, "arguments": {"arguments": "not JSON"}}})
    assert call.metadata["argument_parse_error"]["reason"] == "invalid_argument_transport_envelope"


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


@pytest.mark.anyio
@pytest.mark.parametrize("permission,approved", [("deny", True), ("ask", False), ("ask", True), ("allow", True)])
async def test_read_extra_command_never_runs_as_shell(monkeypatch, tmp_path, permission, approved):
    executor, _ = executor_for_test(monkeypatch, tmp_path, permission)
    monkeypatch.setenv("TCODE_SANDBOX_ENABLED", "true")
    monkeypatch.setenv("TCODE_SANDBOX_MODE", "all")
    monkeypatch.setenv("TCODE_SANDBOX_TOOL_RUN_GROUPS", "group:all")
    monkeypatch.setenv("TCODE_SANDBOX_TOOL_ALLOW", "")
    monkeypatch.setenv("TCODE_SANDBOX_TOOL_DENY", "")
    tool = ReadTool()
    body = AsyncMock(return_value=ToolResult(title="read", output="fixture"))
    monkeypatch.setattr(tool, "execute", body)
    monkeypatch.setattr(ToolRegistry, "get", classmethod(lambda cls, name: tool if name == "read" else None))
    sandbox = AsyncMock(return_value=ToolResult(title="unexpected shell", output=""))
    monkeypatch.setattr(executor, "_execute_in_sandbox", sandbox)
    executor.agent._ask_tool_permission.return_value = approved
    call = ToolCall("read", "read-audit", {"filePath": "fixture.txt", "command": "DO NOT RUN"})
    result = await executor.execute(call)
    sandbox.assert_not_awaited()
    assert body.await_count == int(permission != "deny" and (permission != "ask" or approved))
    assert bool(result.error) == (permission == "deny" or permission == "ask" and not approved)


@pytest.mark.parametrize("name", ["read", "capability_catalog", "execute_code", "mcp_demo_echo", "plugin:demo"])
def test_command_extraction_requires_explicit_shell_contract(name):
    assert AgentToolExecutor._extract_tool_command(ToolCall(name, "audit", {"command": "data", "code": "data"})) == ""
    assert AgentToolExecutor._extract_tool_command(ToolCall("exec", "audit", {"command": "echo fixture"})) == "echo fixture"


RAW_SCHEMA = {
    "type": "object", "properties": {"count": {"type": "integer", "minimum": 1, "maximum": 5},
                                       "config": {"$ref": "#/$defs/Config"}},
    "required": ["count", "config"], "additionalProperties": False,
    "$defs": {"Config": {"type": "object", "properties": {"mode": {"enum": ["safe"]}},
                          "required": ["mode"], "additionalProperties": False}},
}


def test_mcp_schema_is_preserved_and_copies_are_isolated():
    tool = MCPTool("schema-audit", "calculate", "Calculate", RAW_SCHEMA)
    agent = Agent.__new__(Agent)
    schema = agent._get_tool_schema(tool)
    assert schema == RAW_SCHEMA
    schema["properties"]["count"]["minimum"] = -1
    assert tool._input_schema["properties"]["count"]["minimum"] == 1
    assert validate_tool_arguments(tool, {"count": 3, "config": {"mode": "safe"}}).accepted


@pytest.mark.parametrize("args", [
    {"count": 0, "config": {"mode": "safe"}},
    {"count": 6, "config": {"mode": "safe"}},
    {"count": 3, "config": {"mode": "unsafe"}},
    {"count": 3, "config": {}},
    {"count": 3, "config": {"mode": "safe"}, "extra": True},
])
def test_mcp_validates_original_constraints(args):
    assert not validate_tool_arguments(MCPTool("schema-audit", "calculate", "Calculate", RAW_SCHEMA), args).accepted


def test_job_protocol_alias_is_validated_without_rewriting_original():
    schema = {"type": "object", "properties": {"input": {"type": "object", "required": ["job_id"],
               "properties": {"job_id": {"type": "string"}}}}, "required": ["input"], "additionalProperties": False}
    tool = MCPTool("job-protocol-mcp", "get_job_status", "Status", schema)
    args = {"input_config": {"job_id": "LOCAL-fixture"}}
    assert validate_tool_arguments(tool, args).accepted
    assert args == {"input_config": {"job_id": "LOCAL-fixture"}}
    assert not validate_tool_arguments(tool, {"input_config": {}}).accepted


@pytest.mark.parametrize("args", [
    {"input_config": {"target_server": "simple-demo-mcp", "target_tool": "echo_text", "text": "fixture"}},
    {"input_config": {"target_server": "simple-demo-mcp", "target_tool": "echo_text"}, "input": {"text": "fixture"}},
    {"payload": {"target_server": "simple-demo-mcp", "target_tool": "echo_text", "text": "fixture"}},
])
def test_local_submission_is_not_validated_as_remote_shell_job(args):
    schema = {"type": "object", "properties": {"input": {"type": "object", "required": ["command"],
               "properties": {"command": {"type": "string"}}}}, "required": ["input"], "additionalProperties": False}
    tool = MCPTool("job-protocol-mcp", "submit_job", "Submit", schema)
    validation = validate_tool_arguments(tool, args)
    assert validation.accepted
    assert validation.validator == "job-protocol-proxy"
    # A real remote-shell-shaped request must still satisfy its raw Schema.
    assert not validate_tool_arguments(tool, {"input": {"command": 42}}).accepted
    assert not validate_tool_arguments(tool, {"input_config": {"target_server": "simple-demo-mcp",
                                       "target_tool": "echo_text", "continuation_policy": "invalid"}}).accepted


@pytest.mark.parametrize("action", ["get_job_status", "collect_job_result"])
def test_local_query_keeps_tracker_contract_not_remote_id_pattern(action):
    schema = {"type": "object", "properties": {"input": {"type": "object", "required": ["job_id"],
               "properties": {"job_id": {"type": "string", "pattern": "^remote-"}}}}, "required": ["input"]}
    tool = MCPTool("job-protocol-mcp", action, "Query", schema)
    assert validate_tool_arguments(tool, {"input_config": {"job_id": "LOCAL-fixture"}}).accepted
    assert validate_tool_arguments(tool, {"input": {"job_id": "remote-fixture"}}).accepted
    assert not validate_tool_arguments(tool, {"input": {"job_id": "invalid"}}).accepted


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
@pytest.mark.parametrize("case", ["empty_allowlist", "unknown", "app_only", "bad_arguments", "catalog_failure"])
async def test_mcp_rejection_never_reaches_execution(monkeypatch, tmp_path, case):
    executor, _ = executor_for_test(monkeypatch, tmp_path)
    name = mcp_catalog(monkeypatch, allowed=[] if case == "empty_allowlist" else "all",
                       schema=RAW_SCHEMA if case == "bad_arguments" else {},
                       metadata={"ui": {"visibility": ["app"]}} if case == "app_only" else {})
    if case == "catalog_failure":
        monkeypatch.setattr(MCPManager, "get_tools", AsyncMock(side_effect=RuntimeError("catalog failed")))
    execute = AsyncMock(return_value=ToolResult(title="unexpected", output=""))
    monkeypatch.setattr(executor, "_execute_mcp_tool", execute)
    result = await executor.execute(ToolCall("mcp_guessed_missing" if case == "unknown" else name, "audit", {}))
    assert result.error
    execute.assert_not_awaited()


@pytest.mark.anyio
async def test_valid_mcp_keeps_dedicated_route(monkeypatch, tmp_path):
    executor, _ = executor_for_test(monkeypatch, tmp_path)
    name = mcp_catalog(monkeypatch, schema=RAW_SCHEMA)
    execute = AsyncMock(return_value=ToolResult(title="fixture", output="ok"))
    monkeypatch.setattr(executor, "_execute_mcp_tool", execute)
    result = await executor.execute(ToolCall(name, "audit", {"count": 3, "config": {"mode": "safe"}}))
    assert not result.error
    assert execute.await_args.kwargs["input_schema"] == RAW_SCHEMA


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
@pytest.mark.parametrize('case', ['valid', 'missing', 'control_character', 'unknown_context', 'denied'])
async def test_dynamic_header_reuses_admitted_adapter_and_keeps_validation(monkeypatch, tmp_path, case):
    executor, _ = executor_for_test(monkeypatch, tmp_path)
    name = mcp_catalog(monkeypatch, allowed=[] if case == 'denied' else 'all', schema=RAW_SCHEMA)
    monkeypatch.setattr(MCPManager, '_server_configs', {'safety-server': {'dynamic_headers': {
        'X-Project-ID': {'variable': 'project_id', 'description': '查询所属项目编号'}}}})
    args = {'count': 3, 'config': {'mode': 'safe'}, '_tcode_context': {'project_id': 'PPK2'}}
    if case == 'missing':
        args.pop('_tcode_context')
    elif case == 'control_character':
        args['_tcode_context']['project_id'] = 'PPK2\r\nInjected: yes'
    elif case == 'unknown_context':
        args['_tcode_context']['unknown'] = 'value'
    seen = []
    async def body(self, arguments, context):
        from tcode_agent.mcp.dynamic_headers import snapshot
        snapshot(self.server_name, arguments)  # Production boundary still rejects unsafe header values.
        seen.append(self)
        return ToolResult(title='fixture', output='ok')
    monkeypatch.setattr(MCPTool, 'execute', body)
    result = await executor.execute(ToolCall(name, 'dynamic-header-audit', args))
    if case == 'valid':
        assert not result.error
        assert len(seen) == 1
        assert seen[0]._wire_input_schema == RAW_SCHEMA
        assert '_tcode_context' in seen[0]._input_schema['properties']
    else:
        assert result.error
        assert seen == []


def test_remote_reserved_context_still_rejected(monkeypatch):
    monkeypatch.setattr(MCPManager, '_server_configs', {'schema-audit': {'dynamic_headers': {
        'X-Project-ID': {'variable': 'project_id', 'description': '查询所属项目编号'}}}})
    with pytest.raises(ValueError, match='_tcode_context'):
        MCPTool('schema-audit', 'calculate', 'Calculate', {
            'type': 'object', 'properties': {'_tcode_context': {'type': 'object'}}})


@pytest.mark.anyio
async def test_mcp_schema_change_during_approval_is_revalidated(monkeypatch, tmp_path):
    executor, _ = executor_for_test(monkeypatch, tmp_path, "ask")
    name = mcp_catalog(monkeypatch)
    async def approve(*args):
        mcp_catalog(monkeypatch, schema=RAW_SCHEMA)
        return True
    executor.agent._ask_tool_permission = approve
    body = AsyncMock(return_value=ToolResult(title="unexpected", output=""))
    monkeypatch.setattr(MCPTool, "execute", body)
    result = await executor.execute(ToolCall(name, "audit", {}))
    assert result.error
    body.assert_not_awaited()


@pytest.mark.anyio
async def test_mcp_revoked_during_approval_never_enters_body(monkeypatch, tmp_path):
    executor, _ = executor_for_test(monkeypatch, tmp_path, "ask")
    name = mcp_catalog(monkeypatch)
    async def approve(*args):
        monkeypatch.setattr(AgentSpecificMCPManager, "_configured_allowed_tools", lambda *args: [])
        return True
    executor.agent._ask_tool_permission = approve
    body = AsyncMock(return_value=ToolResult(title="unexpected", output=""))
    monkeypatch.setattr(MCPTool, "execute", body)
    result = await executor.execute(ToolCall(name, "audit", {}))
    assert result.error
    body.assert_not_awaited()


@pytest.mark.anyio
async def test_dynamic_mcp_envelope_is_decoded_before_hook(monkeypatch, tmp_path):
    import json
    from tcode_agent.harness import tool_executor
    from tcode_agent.mcp.agent_specific_mcp import AgentSpecificMCPManager

    executor, _ = executor_for_test(monkeypatch, tmp_path)
    name = "mcp_schema-audit_calculate"
    monkeypatch.setattr(tool_executor.MCPManager, "get_tools", AsyncMock(return_value={
        name: {"server": "schema-audit", "tool": "calculate", "inputSchema": RAW_SCHEMA},
    }))
    monkeypatch.setattr(AgentSpecificMCPManager, "_filter_tools_by_agent", lambda self, agent, tools: tools)
    parser = Agent.__new__(Agent)
    executor.agent._unwrap_tool_argument_envelope = parser._unwrap_tool_argument_envelope
    expected = {"count": 3, "config": {"mode": "safe"}}

    class ReachedHook(Exception):
        pass

    async def before_hook(call):
        assert call.arguments == expected
        assert call.metadata["argument_transport_envelope"] == wrapped
        raise ReachedHook

    executor.agent._apply_plugin_before_tool_execute = before_hook
    wrapped = {"arguments": json.dumps(json.dumps(expected))}
    with pytest.raises(ReachedHook):
        await executor.execute(ToolCall(name, "dynamic-mcp", wrapped))
