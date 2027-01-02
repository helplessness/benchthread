"""Static profiles select resources only. They never grant a route or filesystem access."""
import asyncio
from types import SimpleNamespace as Row

import pytest

from tcode_agent.agent.agents import BuiltinAgents
from tcode_agent.mcp.agent_specific_mcp import AgentSpecificMCPManager, MCPManager
from tcode_agent.plugins import packaged
from tcode_agent.team import session_bootstrap
from tcode_agent.team.catalog import TeamCatalog, TeamCatalogEntry
from tcode_agent.workflow.registry import WorkflowTemplateRegistry as Templates


def test_worker_catalog_rebuild_keeps_ids_whitelists_and_owner(tmp_path, monkeypatch):
    created = {}

    async def ensure(spec):
        if spec.session_id in created:
            return False
        created[spec.session_id] = spec
        return True

    monkeypatch.setattr(session_bootstrap, "ensure_fixed_worker", ensure)
    for field in ("_custom_agents", "_custom_agent_sources", "_custom_agent_registrations"):
        monkeypatch.setattr(BuiltinAgents, field, dict(getattr(BuiltinAgents, field)))
    team = TeamCatalog.get_by_key("protein", available_only=True)
    owner = dict(tenant_id="acme", user_id="u", workspace_id="w")
    def start():
        return asyncio.run(session_bootstrap.ensure_session_team_workers(
            session_id="team-session", agent_name=team.runtime_agent, workdir=str(tmp_path), owner=owner))
    assert len(start()) == len(team.workers) == 10
    spec = created["protein-team-session-generalist"]
    assert spec.memory_key == "protein_orchestrator:generalist"
    assert spec.metadata["shared_memory_key"] == spec.memory_key
    assert (spec.user_id, spec.tenant_id, spec.workspace_id) == ("u", "acme", "w")
    BuiltinAgents._custom_agents.pop(spec.agent_name)
    assert not start()
    assert BuiltinAgents.get(spec.agent_name) is not None
    assert not spec.deletable
    assert any(s.peer_whitelist for s in created.values())


def test_plugin_team_cannot_use_packaged_workers_by_reusing_a_key():
    from tcode_agent.team.team_config import fixed_config
    other = TeamCatalogEntry(key="protein", display_name="other", runtime_agent="build", source="test-plugin")
    assert fixed_config(other) == {}


def test_agent_filter_does_not_give_a_partial_name_or_hidden_route_access(monkeypatch):
    manager = AgentSpecificMCPManager()
    server = "personal-layout"
    def tool(name):
        return Row(server_name=name, _tool_name="format", id="mcp_" + name + "_format")
    offered = [tool(server), tool(server+"-extra"), tool("denied")]
    monkeypatch.setattr(MCPManager, "get_server_route_info", lambda s: {"user_callable": s != "denied"})
    monkeypatch.setattr(manager, "_configured_allowed_tools",
                        lambda name: {"team-a":[server], "team-b": ["denied"]}.get(name))
    def visible(name):
        return manager._filter_tools_by_agent(Row(name=name), offered)
    assert visible("team-a") == offered[:1]
    assert visible("team-b") == visible("worker_unknown") == []
    assert visible("general") == offered[:2]


def test_workflow_scope_does_not_invent_mcp_aliases():
    scoped = BuiltinAgents.apply_allowed_tools(
        BuiltinAgents.BUILD, ["read", "private-press.format", "mcp_exact_join"], workflow=True)
    for name in ("read", "mcp_private-press_format", "mcp_exact_join"):
        assert scoped.permits_tool_name(name)
    for name in ("mcp_read_other", "mcp_box_read", "mcp_private_press_format",
                 "mcp_extra-private-press_format", "mcp_private-press_format_all"):
        assert not scoped.permits_tool_name(name)


def test_agent_server_allowlist_does_not_match_punctuation_aliases_or_method_names():
    manager = AgentSpecificMCPManager()
    tool = Row(server_name="personal-layout", _tool_name="format", id="mcp_personal-layout_format")
    for allowed in ("personal-layout", "personal-layout.format", tool.id):
        assert manager._tool_matches_allowed(tool, [allowed])
    for other in ("personal_layout", "PERSONAL-LAYOUT", "personal.layout", "format", "personal-layout-format"):
        assert not manager._tool_matches_allowed(tool, [other])


def test_unlisted_directories_do_not_supply_installation_defaults(tmp_path, monkeypatch):
    import json
    rogue = tmp_path / "rogue"
    rogue.mkdir()
    (rogue / "plugin.json").write_text(json.dumps({"name":"rogue"}))
    (rogue / "extensions.json").write_text(json.dumps(
        {"version":1, "plugin":"rogue", "mcp_filters":{"worker_unknown":"all"}}))
    packaged.installed.cache_clear()
    try:
        with monkeypatch.context() as m:
            m.setattr(packaged, "_ROOT", tmp_path)
            assert not packaged.installed()
            assert packaged.lookup("mcp_filters", "worker_unknown") is None
            assert not Templates.get("protein_design_loop", include_disabled=True)
    finally:
        packaged.installed.cache_clear()


def test_installed_template_keeps_its_key_and_cannot_be_edited_via_host():
    old = Templates.get("protein_design_loop", include_disabled=True)
    assert old and not old.enabled
    with pytest.raises(ValueError, match="read_only"):
        Templates.delete_template(old.template_key)


def test_attachment_is_not_a_team_request_even_with_a_sticky_team(monkeypatch, tmp_path):
    import json
    from tcode_agent.plugins.manager import PluginManager
    from tcode_agent.team.routing import TeamRouteRequest, TeamRoutingPolicy, matches_command
    from tcode_agent.server._shared import _pick_manager_team_delegate
    from tcode_agent.server.agent_selection import normalize_primary_agent_name

    spec = json.loads(packaged.package_file("paper-research-workflow",
        "agents/paper_auto_coordinator.json").read_bytes())
    runtime = spec["name"]
    coordinator = Row(name=runtime, options={"team":spec["team"]})
    monkeypatch.setattr(BuiltinAgents, "get", lambda key: coordinator if key == runtime else None)
    disposers = PluginManager(str(tmp_path))._register_plugin_team_catalog(
        [coordinator], "paper-research-workflow", instance_id="synthetic")
    try:
        team = TeamCatalog.get_by_key("paper", available_only=True)
        assert team and team.runtime_agent == runtime
        for name in ("manager", "build", "explore", "general", ""):
            assert TeamCatalog.resolve_alias(name) == name
            # general is the historical top-level alias for build, independent of attachments.
            assert normalize_primary_agent_name(name) == ("build" if name == "general" else name)
            for message in ("请分析合同.pdf", "用户手册.pdf", "文献团队.pdf", "请概述这篇论文"):
                assert not TeamRoutingPolicy.route(TeamRouteRequest(message, name, "orchestrated",
                    {"paper_inspection":{"pdf_count":2, "requires_ingest":True}}))
                assert not matches_command(message, team.follow_up_commands)
        assert _pick_manager_team_delegate("财务报表.pdf") is None
        assert _pick_manager_team_delegate("文献团队：检索综述")["agent_name"] == runtime
        assert not TeamRoutingPolicy.route(TeamRouteRequest("文献团队：检索综述", "build"))
        assert all(TeamCatalog.resolve_alias(alias) == runtime for alias in spec["team"]["aliases"])
    finally:
        for disposer in disposers:
            disposer()
    assert TeamCatalog.resolve_alias("paper_team") == "paper_team"


def test_approval_is_checked_on_route_assignment_and_every_resume(tmp_path, monkeypatch):
    from tcode_agent.workflow.approval import delegation_refusal, require_workflow_approval
    from tcode_agent.workflow.router import detect_workflow_route

    spec = packaged.installed()["protein-research"]["approval"]
    context = Row(agent=spec["runtime"], extra={"workdir": str(tmp_path)})
    def route(text):
        return detect_workflow_route(text, requested_agent_name=context.agent, workdir=str(tmp_path))
    assert route("继续").intent_family == "brainstorm"
    assert delegation_refusal(context, "test").error == "approval_required"
    assert delegation_refusal(Row(agent="build"), "test") is None
    brief = tmp_path / spec["file"]
    brief.write_text(spec["marker"] + "\nexecution_mode: direct\n")
    assert not delegation_refusal(context, "test")
    assert route("继续").intent_family == "direct_execution"
    assert route("新任务").intent_family == "brainstorm"
    values = require_workflow_approval(spec["template"], tmp_path, {})
    assert values[spec["field"]] == str(brief)
    brief.write_text(spec["marker"] + "\nexecution_mode: workflow_loop\n")
    assert not route("继续").should_start  # original preset remains disabled
    original = tmp_path / "archived.md"
    brief.rename(original)
    brief.symlink_to(original)
    assert delegation_refusal(context, "test").error == "approval_required"
    with pytest.raises(ValueError):
        require_workflow_approval(spec["template"], tmp_path, values)
    with monkeypatch.context() as m:
        m.setattr("tcode_agent.workflow.approval.contributions", lambda key: ())
        assert delegation_refusal(context, "test").error == "approval_required"


def test_contract_fields_do_not_guess_values_or_paths_from_their_names():
    from tcode_agent.workflow.clarifications import build_workflow_questions, infer_answer_from_context
    from tcode_agent.tools.builtin.workflow_run import WorkflowRunParameters

    files = {"uploaded_files":[{"path":"a.pdb"}, {"path":"b.sdf"}]}
    assert build_workflow_questions({}, files, {}) == ({}, [], {})
    _, questions, _ = build_workflow_questions({}, files, None)
    assert {q["metadata"]["workflow_field"] for q in questions if q["required"]} == {
        "target_description", "receptor_path", "ligand_path"}
    values, questions, implicit = build_workflow_questions({}, files, {"required":["receptor_path"]})
    assert not values and not implicit and len(questions) == 1
    assert infer_answer_from_context({"question":"reference ligand"}, files) is None
    assert "receptor_path" not in WorkflowRunParameters.model_json_schema()["properties"]
    assert WorkflowRunParameters(receptor_path="old").input_payload == {"receptor_path":"old"}


def test_failed_calls_pending_receipts_and_model_arguments_are_not_deliverables():
    from tcode_agent.team.coordinator import _recover_worker_result_from_messages as recover
    from tcode_agent.types import Message, ToolCall, ToolState

    call = ToolCall("write","one",{"content":"draft"}, state=ToolState.COMPLETED)
    planned = Message("assistant", "draft", tool_calls=[call])
    assert not recover([planned])
    message = Message("tool","done",tool_calls=[call])
    call.output = "done"
    assert recover([message]) == "done"
    call.tool_name = "custom"
    call.metadata = {"deliverable":{"status":"completed","text":"done"}}
    assert recover([message]) == "done"
    for field, value in (("isError",True),("accepted_async",True),("status","pending"),
                         ("human_review_required",True),("status","failed")):
        call.metadata[field] = value
        assert not recover([message])
        call.metadata.pop(field)
    call.state = ToolState.ERROR
    assert not recover([planned, message])


def test_only_an_explicitly_trusted_installed_package_can_run_in_host(tmp_path, monkeypatch):
    import json
    from tcode_agent.runtime.plugin_admission import plugin_execution_mode as mode

    monkeypatch.delenv("TCODE_PLUGIN_TRUSTED_ALLOWLIST", raising=False)
    name = "example-plugin"
    real = packaged.package_root(name)
    assert mode(name, "trusted", real) == "controlled-host"
    assert mode(name, "isolated", real) == "isolated-worker"
    assert mode(name, "quarantined", real) == "quarantined"
    local = tmp_path / "example_plugin"
    local.mkdir()
    (local / "plugin.json").write_text(json.dumps({"name":name}))
    assert mode(name, "trusted", local) == "isolated-worker"
    alias = tmp_path / "reference"
    alias.symlink_to(real, target_is_directory=True)
    assert mode(name, "trusted", alias) == "isolated-worker"
    monkeypatch.setattr(packaged, "_SHIPPED", packaged._SHIPPED | {"other"})
    assert mode("other", "trusted", tmp_path / "other") == "isolated-worker"
