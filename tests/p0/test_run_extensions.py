"""Run indexing is optional and cannot make stored paths into grants."""
import json
import os
from pathlib import Path
import subprocess

import pytest

from tcode_agent.plugins import host_extensions
from tcode_agent.tools import ToolRegistry
from tcode_agent.tools.capabilities import get_tool_capability
from tcode_agent.workspace import AgentWorkspaceManager as manager
from tcode_agent.workspace import protein_run as runs


def make(tmp_path, domain):
    return manager.create(control_workdir=tmp_path, session_id="demo", task_id="r-" + domain,
                          kind="async-mcp", domain=domain, strategy="protein_run")


def test_generic_job_does_not_load_a_domain_index(tmp_path):
    job = make(tmp_path, "async-mcp")
    manager.inspect(job)
    assert not job.error
    assert not host_extensions.run_index(job)
    assert "protein_candidate" not in runs.execution_prompt_hint(job)
    assert not (Path(job.workspace_root) / "candidates.json").exists()


def test_legacy_registry_survives_missing_package_and_no_external_reads(tmp_path, monkeypatch):
    job = make(tmp_path, "protein")
    index = host_extensions.run_index(job)
    assert index and ToolRegistry.get("protein_candidate").parameters.model_json_schema()["required"] == ["action"]
    assert get_tool_capability("protein_candidate").supports_review
    root = Path(job.workspace_root)
    path = root / "outputs" / "record.txt"
    path.write_text("approved")
    index.register_candidate(root, candidate_id="example", artifact_paths=["outputs/record.txt"])
    manager.inspect(job)
    assert not job.error and job.candidate_registry["candidate_count"] == 1
    old = (root / "candidates.json").read_bytes()
    with monkeypatch.context() as change:
        change.setattr(host_extensions, "_REGISTRY", {})
        assert not host_extensions.run_index(job)
        job.candidate_registry = {}
        runs.hydrate_persisted_state(job)
        manager.inspect(job)
        assert json.loads(Path(job.manifest_path).read_bytes())["candidate_registry"]["candidate_count"] == 1
        assert (root / "candidates.json").read_bytes() == old
    foreign = tmp_path / "outside.txt"
    foreign.write_text("unrelated")
    link = path.with_name("linked.txt")
    link.symlink_to(foreign)
    shared = path.with_name("other.txt")
    os.link(foreign, shared)
    for file in (foreign, link, shared, root / "outputs" / ".." / "manifest.json"):
        with pytest.raises((ValueError, OSError)):
            index.register_candidate(root, candidate_id="bad", artifact_paths=[str(file)])
    assert {r["relative_path"] for r in runs._generated_files(job)} == {"outputs/record.txt"}
    decision = dict(candidate_id="example", evidence=["ref"], reason="fixture", review_verdict="PASS")
    with pytest.raises(PermissionError):
        index.promote_candidate(root, actor="arbitrary", **decision)
    path.write_text("changed")
    with pytest.raises(ValueError, match="changed"):
        index.promote_candidate(root, actor="worker_verifier", **decision)
    assert not (root / "outputs" / "promoted").exists()
    assert foreign.read_text() == "unrelated"


def test_damaged_index_is_not_replaced_by_empty_registry(tmp_path):
    job = make(tmp_path, "protein")
    record = Path(job.workspace_root) / "candidates.json"
    record.write_bytes(b"{broken")
    manager.inspect(job)
    assert job.error and record.read_bytes() == b"{broken"


def test_unregistered_role_prefix_does_not_grant_shared_workspace(tmp_path, monkeypatch):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    monkeypatch.delenv("TCODE_AGENT_WORKSPACE_STRATEGY", raising=False)
    for role in ("paper_unregistered", "worker_paper_unregistered", "protein_unregistered"):
        assert manager.resolve_strategy(control_workdir=tmp_path, agent_name=role) == "git_worktree"
