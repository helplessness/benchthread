"""Desktop jobs keep the same data lease and only the local owner's explicit targets."""
import json
import os
from types import SimpleNamespace

import pytest

from tcode_agent.maintenance.paths import Blocked
from tcode_agent.mcp.route_permissions import get_agent_allowed_routed_servers
from tcode_agent.plugins.async_targets import save_binding
from tcode_agent.server.desktop_config import prepare_services


@pytest.mark.parametrize("native", [False, True])
def test_bridge_inherits_the_desktop_reservation(home, desktop, monkeypatch, native):
    from tcode_agent.runtime.sandbox import macos_native

    monkeypatch.setattr(macos_native, "probe", lambda: native)
    with desktop() as (root, _, control):
        original = control.claim["targets"]["locations"]
        prepare_services(home, root)
        assert control._verify_paths()["locations"] == original
        # A worker using a different path must still be rejected.
        for key in ("TCODE_MCP_CONFIG", "TCODE_PLUGIN_RUNTIME_ROOT"):
            with monkeypatch.context() as change:
                change.setenv(key, str(home / "foreign"))
                assert control._verify_paths()["locations"] != original


@pytest.mark.parametrize("leaf", ["desktop-mcp.effective.json", "plugin-workers"])
def test_desktop_generated_paths_cannot_be_linked(home, desktop, leaf):
    with desktop() as (root, _, control):
        (root / ".tcode" / leaf).symlink_to(home / "foreign")
        with pytest.raises(Blocked, match="linked_control"):
            control._verify_paths()


def test_fresh_desktop_routes_only_approved_targets_in_this_project(desktop, monkeypatch):
    with desktop() as (root, actor, _):
        work = root / "workdirs" / actor.tenant_id / actor.user_id / actor.workspace_id
        owner = f"{actor.tenant_id}/{actor.user_id}"
        context = SimpleNamespace(agent="build", extra=dict(
            workdir=str(work), tenant_id=actor.tenant_id, user_id=actor.user_id, workspace_id=actor.workspace_id,
        ))
        for name, principal, enabled in [
            ("numbers", owner, True), ("removed", owner, False), ("other", "local/other", True),
        ]:
            save_binding(work, principal, "mcp-config", name, {
                "origin": "mcp-config", "alias": name, "server": "plugin-" + name,
                "active": enabled, "approved": enabled,
            })
        for agent in ("build", "general", "restricted"):
            context.agent = agent
            assert get_agent_allowed_routed_servers(context) == (set() if agent == "restricted" else {"numbers"})
        context.agent = "build"
        with monkeypatch.context() as change:
            change.delenv("TCODE_DESKTOP_MANAGED")
            assert get_agent_allowed_routed_servers(context) == set()
        policy = work / "mcp_agent_config.json"
        for body in ("{", '{"agents":{}}', '{"agents":{"build":{"allowed_tools":[]}}}'):
            policy.write_text(body)
            assert get_agent_allowed_routed_servers(context) == set()
        policy.unlink()
        context.extra["workdir"] = os.fspath(work.parent / "separate")
        assert get_agent_allowed_routed_servers(context) == set()
        assert not (work.parent / "separate").exists()


def test_enabled_desktop_services_are_literal_and_do_not_override_policy(desktop, monkeypatch):
    with desktop() as (root, actor, _):
        work = root / "workdirs" / actor.tenant_id / actor.user_id / actor.workspace_id
        context = SimpleNamespace(agent="build", extra={"workdir": str(work)})
        effective = root / ".tcode/desktop-mcp.effective.json"
        enabled = {"url": "https://example.test/mcp", "invocation_mode": "async"}
        effective.write_text(json.dumps({
            "all": enabled, "sum": enabled, "job-protocol-mcp": enabled, "plugin-other": enabled,
            "off": {**enabled, "enabled": False}, "direct": {**enabled, "invocation_mode": "direct"},
        }))
        monkeypatch.setenv("TCODE_MCP_CONFIG", str(effective))
        assert get_agent_allowed_routed_servers(context) == {"all", "sum"}
        (work / "mcp_agent_config.json").write_text('{"agents":{"build":{"allowed_routed_servers":[]}}}')
        assert get_agent_allowed_routed_servers(context) == set()
