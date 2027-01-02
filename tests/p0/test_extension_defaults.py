"""Exercise clean public defaults without reading the developer's deployment."""
import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_new_configuration_uses_explicit_connections_and_preserves_user_edits(tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    command = shutil.copy(ROOT / "scripts/init_local_config.sh", scripts)
    shutil.copytree(ROOT / "config/templates", tmp_path / "config/templates")
    subprocess.run(["bash", command], cwd=tmp_path, check=True)
    local = tmp_path / ".tcode-local"
    for name in ["mcp", "mcp_job_protocol_only", "mcp_exec_only"]:
        assert json.loads((local / (name+".json")).read_bytes()) == {}
    assert set(json.loads((local / "mcp_agent_config.json").read_bytes())["agents"]) == {"build", "general"}
    defaults = (local / "symphony_route.env").read_text()
    assert not any(term in defaults for term in ["simple-demo-mcp","boltz-mcp","gnina-mcp"])
    assert "SYMPHONY_NEVER_ROUTE_MCP_SERVERS=job-protocol-mcp\n" in defaults
    assert "TCODE_PROTEIN_RUN_ASYNC_SERVERS=" not in defaults
    custom = b'{"my-builder":{"enabled":false}}\n'
    (local / "mcp.json").write_bytes(custom)
    subprocess.run(["bash", command, "--all"], cwd=tmp_path, check=True)
    assert (local / "mcp.json").read_bytes() == custom


@pytest.mark.parametrize("server", ["local-formatter", "simple-demo-mcp", "unlisted"])
def test_default_review_uses_submission_scope_and_respects_explicit_rules(server, monkeypatch, tmp_path):
    from tcode_agent.mcp._utils import _check_human_review_required
    from tcode_agent.server import auth
    from tcode_agent.server.human_review_api import _evaluate_human_review

    review = ROOT / "config/templates/human_review.example.json"
    policy = json.loads(review.read_bytes())
    monkeypatch.setenv("HUMAN_REVIEW_CONFIG_PATH",str(review))
    monkeypatch.setenv("HUMAN_REVIEW_ENABLED","true")
    monkeypatch.delenv("TCODE_DESKTOP_MANAGED", raising=False)
    monkeypatch.delenv("TCODE_HUMAN_REVIEW_API_BASE", raising=False)
    monkeypatch.setattr(auth,"auth_required",lambda:False)
    context = SimpleNamespace(extra={"workdir":str(tmp_path)}, messages=[])
    result = asyncio.run(_check_human_review_required(
        server, "format", {}, user_message="run", context=context, async_admission=True, routed_submission=True))
    assert result.get("requires_review") is True and result.get("trigger") == "routed_submission", result
    payload = {"tool_server":server,"tool_name":"format","async_admission":True}
    def check():
        return _evaluate_human_review(payload, policy, allowed_workdir_root=str(tmp_path))
    assert check()["requires_review"] is False
    policy["required_review_tools"][server] = {"tools":["format"],"reason":"operator"}
    assert check()["reason"] == "operator"
    payload["routed_submission"] = True
    assert check()["reason"] == "operator"
    policy.pop("review_routed_submissions")
    assert check()["reason"] == "operator"
    payload["tool_name"] = "other"
    assert check()["requires_review"] is False
