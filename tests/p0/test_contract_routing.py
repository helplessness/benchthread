"""Common admission, wire validation and file isolation with no installed services."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from tcode_agent.mcp import artifact_boundary, custom_targets, dynamic_headers
from tcode_agent.mcp._symphony import build_job_protocol_submit_input
from tcode_agent.mcp.manager_auto import MCPManager
from tcode_agent.mcp.parameter_contract import business_arguments
from tcode_agent.plugins import async_targets
from tcode_agent.runtime.platform_capabilities.policy import PlatformCapabilityPolicy
from tcode_agent.server.job_protocol import _file_contract
from tcode_agent.tools.base import ToolContext
from tcode_agent.workspace import async_protein_run as runs
from tcode_agent.workspace.input_resources import declared_resource_paths, pin_input_file_contract


SERVER = "journal-test-c4"
TOOL = "normalize_notes"


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    for key in ("TCODE_DESKTOP_MANAGED", "TCODE_INTERNAL_JOB_PROTOCOL_URL", "TCODE_PROTEIN_RUN_ASYNC_SERVERS",
                "TCODE_PROTEIN_RUN_ASYNC_TRACKING", "TCODE_LAZY_ARTIFACT_MCP_SERVERS",
                "TCODE_PLATFORM_BRIDGE_JOB_TARGETS", "TCODE_PLATFORM_BRIDGE_JOB_TOOLS"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(MCPManager, "_server_configs", {})
    return ToolContext("session", "turn", "build", None, extra={
        "workdir": str(tmp_path), "tenant_id": "a", "user_id": "b", "workspace_id": "c"})


def test_route_fields_are_not_business_arguments(ctx):
    fields = {"properties": {"value": {"type": "number"}}, "additionalProperties": False}
    wrapped = {"arguments": '{"value":0}', "_tcode_context": {"unapproved": True}}
    assert business_arguments(wrapped, fields) == {"value": 0}
    assert business_arguments(wrapped, fields, context_rules=True) == {
        "value": 0, "_tcode_context": {"unapproved": True}}
    declared = {"properties": {"arguments": {}, "_tcode_context": {}}}
    assert business_arguments(wrapped, declared) == wrapped
    assert business_arguments(wrapped, {**fields, "x-tcode-arguments": "literal"}) == wrapped
    assert business_arguments(wrapped, None) == wrapped
    with pytest.raises(ValueError):
        business_arguments({"arguments": {"workspace_id": "foreign"}, "workspace_id": "c"}, fields)
    raw = {"value": 0, "description": "/a/../b"}
    submit = build_job_protocol_submit_input(server_name=SERVER, tool_name=TOOL, tool_args=raw, context=ctx)
    assert submit["arguments"] == raw
    assert (submit["tenant_id"], submit["user_id"], submit["workspace_id"]) == ("a", "b", "c")


def test_file_names_and_workspace_extra_cannot_authorize_a_read(ctx, tmp_path, monkeypatch):
    (tmp_path / "notes.log").write_text("not an input")
    args = {"input_file": "notes.log", "name": str(tmp_path / "notes.log")}
    ctx.extra["files"] = [{"pointer": "/name", "kind": "file"}]
    upload = AsyncMock()
    monkeypatch.setattr(artifact_boundary, "upload_file_as_artifact", upload)
    assert declared_resource_paths(SERVER, TOOL, args, context=ctx) is None
    assert runs._argument_path_bindings(args, ctx, server_name=SERVER, tool_name=TOOL) == []
    assert asyncio.run(artifact_boundary.prepare_mcp_artifact_arguments(SERVER, TOOL, args, ctx)) == (args, [])
    monkeypatch.setenv("TCODE_LAZY_ARTIFACT_MCP_SERVERS", SERVER)
    with pytest.raises(artifact_boundary.ArtifactBoundaryError):
        asyncio.run(artifact_boundary.prepare_mcp_artifact_arguments(SERVER, TOOL, args, ctx))
    upload.assert_not_awaited()
    link = runs.ensure_for_submission(context=ctx, identifier="LOCAL-01", server_name=SERVER,
                                      tool_name=TOOL, arguments=args)
    assert link and runs.saved_submission_bindings(link) == []
    monkeypatch.setenv("TCODE_PROTEIN_RUN_ASYNC_TRACKING", "off")
    assert not runs.should_track_server(SERVER)


def test_alias_is_not_a_permission_or_a_transport_declaration(ctx, tmp_path):
    registry = "plugin-" + "a" * 32
    for service in ("plugin-short", registry):
        with pytest.raises(ValueError):
            dynamic_headers.rules_for(service, ctx)
        with pytest.raises(ValueError):
            custom_targets.registered_target(ctx, service, TOOL)
    target = {"origin": "mcp-config", "tools": [{"name": TOOL, "files": []}]}
    row = dict(declaration=target, version="v1", active=True, server=registry, origin="mcp-config")
    async_targets.save_binding(tmp_path, "a/other", "mcp-config", "alias", row)
    ctx._custom_mcp_targets = {registry: target}
    with pytest.raises(ValueError):
        custom_targets.registered_target(ctx, registry, TOOL)
    async_targets.save_binding(tmp_path, "a/b", "mcp-config", "alias", row)
    assert custom_targets.registered_target(ctx, registry, TOOL) == target
    with pytest.raises(ValueError):
        custom_targets.registered_target(ctx, registry, "unregistered")
    async_targets.save_binding(tmp_path, "a/b", "mcp-config", "alias", {**row, "active": False})
    with pytest.raises(ValueError):
        dynamic_headers.rules_for(registry, ctx)


def test_tracking_and_published_files_never_extend_the_bridge(ctx, monkeypatch):
    contract = _file_contract(SERVER, TOOL, [])
    pin_input_file_contract(ctx, SERVER, TOOL, contract)
    with pytest.raises(ValueError):
        pin_input_file_contract(ctx, SERVER, TOOL, {**contract, "schema_hash": "new"})
    assert runs.should_track_server(SERVER)
    policy = PlatformCapabilityPolicy()
    assert not policy.allows_job_tool(SERVER, TOOL)
    assert not policy.allows_job_tool("simple-demo-mcp", "echo_text")
    monkeypatch.setenv("TCODE_PLATFORM_BRIDGE_JOB_TARGETS", SERVER)
    assert not PlatformCapabilityPolicy().allows_job_tool(SERVER, TOOL)
    monkeypatch.setenv("TCODE_PLATFORM_BRIDGE_JOB_TOOLS", f"{SERVER}/{TOOL}")
    assert PlatformCapabilityPolicy().allows_job_tool(SERVER, TOOL)
    assert not PlatformCapabilityPolicy().allows_job_tool(SERVER, "other")


def test_final_validation_checks_the_exact_wire_shape_and_version(ctx, monkeypatch):
    from tcode_agent.runtime import bridge_worker
    submit = {"target_server": SERVER, "target_tool": TOOL, "tenant_id": "a", "user_id": "b",
              "workspace_id": "c", "arguments": {"value": 0}, "target_version": "1"}
    described = {**submit, "ok": True, "schema_hash": "abcd", "validation": {"valid": True}}
    broker = AsyncMock(return_value=described)
    monkeypatch.setattr(MCPManager, "call_tool", broker)
    check = lambda: asyncio.run(bridge_worker._validate_submission(submit, {"schema_hash": "abcd"}))
    check()
    assert broker.await_args.args[1] == "describe_target_tool"
    assert broker.await_args.args[2]["input"]["arguments"] == submit["arguments"]
    for change in ({"ok": False}, {"target_tool": "wrong"}, {"validation": {"valid": False}},
                   {"schema_hash": "new"}, {"target_version": "2"}):
        broker.return_value = {**described, **change}
        with pytest.raises(ValueError):
            check()
    registered = {**submit, "target_server": "plugin-" + "a" * 32}
    owner = {"owner": "a/other", "server": registered["target_server"], "version": "1",
             "tools": [{"name": TOOL}]}
    monkeypatch.setattr(async_targets, "gateway", AsyncMock(return_value=owner))
    with pytest.raises(PermissionError):
        asyncio.run(bridge_worker._registered_submission(registered))
    owner["owner"] = "a/b"
    assert asyncio.run(bridge_worker._registered_submission(registered))
