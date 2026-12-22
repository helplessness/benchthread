"""P0-3/8. Real local stores; no service keys, agents or providers needed."""

from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from tcode_agent.maintenance.guard import Control
from tcode_agent.maintenance.inventory import template_difference, workflows
from tcode_agent.maintenance.paths import Blocked, digest
from tcode_agent.maintenance.recovery import Recovery
from tcode_agent.maintenance.snapshot import (
    _files, capture, inspect_snapshot, restore_copy, verified,
)
from tcode_agent.swarm.observability import SwarmTraceStore as Swarm
from tcode_agent.workflow.drafts import WorkflowDraftStore as Draft
from tcode_agent.workflow.manager import WorkflowRunManager as Runs
from tcode_agent.workflow.registry import WorkflowTemplateRegistry as Templates

DEMO = {
    "template_key": "local-check", "display_name": "Demo", "domain": "test",
    "stages": [{"stage_id": "check", "depends_on": [], "label": "lookup",
                "call_type": "agent", "owner": "build", "prompt": "verify", "allowed_tools": []}],
}


def draft(root):
    return Draft.create(template=DEMO, session_id="session-a", user_id="a",
                        workdir=root, goal="test", model="none")


def run(root, form=None, **changes):
    metadata = {"user_id": "a", "tenant_id": "lab", "workspace_id": "a-work"}
    if form:
        metadata.update(created_from="temporary_workflow_draft", workflow_draft_id=form["draft_id"])
    return Runs.create_run_from_template(template=Templates.validate_payload(DEMO), session_id="session-a",
                                         metadata={**metadata, **changes}, workdir=root).run_id


def pair(root):
    form = draft(root)
    rid = run(root, form)
    return Draft.transition(form["draft_id"], status="running", source_run_id=rid, user_id="a", workdir=root)


def swarm(root):
    Swarm.start(run_id="group", session_id="session-a", workdir=str(root), topology="test",
                bus_backend="local", agent_names=["m"], max_rounds=1)
    Swarm.append_event("group", kind="note", payload={"received": True}, workdir=str(root))


def test_offline_empty_and_separate_swarms(station):
    assert workflows(station) == ({"drafts": 0, "runs": 0, "swarms": 0}, set())
    assert not station.exists()
    with Control(station).hold(create=True) as c:
        for name in ("A", "B"):
            root = station / name
            run(root)
            draft(root)
            pair(root)
            swarm(root)
            Swarm.append_event("group", kind="note", payload={"root": name}, workdir=str(root))
        original = _files(station)
        capture(c, freeze=True)
        info = inspect_snapshot(c)
        assert info["issues"] == []
        assert info["counts"] == {"drafts": 4, "runs": 4, "swarms": 2}
        assert _files(station) == original
        dest = restore_copy(c, station.parent / "recovered")
        for name in ("A", "B"):
            record = dest / "data" / name / ".tcode/runtime/swarm_runs/group.json"
            trace = json.loads(record.read_bytes())
            assert trace["status"] == "running"
            assert trace["events"][-1]["root"] == name


@pytest.mark.parametrize("problem,expected", [
    ("draft", "draft_missing"), ("run", "run_link_mismatch"), ("old", "ambiguous_runs"),
    ("confirm", "run_link_missing"), ("operation", "duplicate_operation"),
    ("reserved", "reservation_pending"), ("unmatched", "reservation_mismatch"),
    ("owner", "draft_owner_mismatch"), ("temporary", "pending_file"),
    ("bad", "invalid_record"), ("swarm", "invalid_swarm"), ("broken-swarm", "invalid_record"),
])
def test_workflow_inventory_checks_both_directions_without_scheduling(station, problem, expected):
    with Control(station).hold(create=True) as c:
        form = draft(station)
        rid = run(station, form, operation_id="once")
        folder = station / ".tcode/workflow"
        if problem not in {"confirm", "reserved", "unmatched"}:
            form = Draft.transition(form["draft_id"], status="running", source_run_id=rid,
                                    user_id="a", workdir=station)
        if problem == "draft":
            Draft._path(form["draft_id"], station).unlink()
        elif problem == "run":
            (folder / "runs" / (rid + ".json")).unlink()
        elif problem in {"old", "operation"}:
            run(station, form, operation_id="once" if problem == "operation" else "retry")
        elif problem in {"reserved", "unmatched"}:
            form["reservation"] = {"run_id": rid if problem == "reserved" else "another"}
            Draft._write(form, station)
        elif problem == "owner":
            form["owner_user_id"] = "b"
            Draft._write(form, station)
        elif problem in {"temporary", "bad"}:
            (folder / "runs" / ("uncommitted.tmp" if problem == "temporary" else "bad.json")).write_bytes(b"{")
        elif "swarm" in problem:
            swarm(station)
            path = Swarm._path("group", str(station))
            path.write_text("{" if problem == "broken-swarm" else '{"run_id":"group","status":"running"}')
        before = _files(station)
        capture(c, freeze=True)
        assert expected in inspect_snapshot(c)["issues"]
        copy = restore_copy(c, station.parent / "frozen")
        with pytest.raises(Blocked, match="unverified_boundary"):
            Recovery(c).check_copy(copy)
        assert _files(station) == before


def test_prior_run_chain_and_deleted_run_require_exact_evidence(station):
    form = pair(station)
    old = form["source_run_id"]
    path = station / ".tcode/workflow/runs" / (old + ".json")
    body = json.loads(path.read_bytes())
    body["status"] = "completed"
    path.write_text(json.dumps(body))
    current = run(station, form, previous_run_id=old, operation_id="second")
    Draft.transition(form["draft_id"], status="running", source_run_id=current, user_id="a", workdir=station)
    assert not workflows(station)[1]
    path.unlink()
    assert "unverified_run_history" in workflows(station)[1]
    (path.parent / (current + ".json")).unlink()
    Draft.transition(form["draft_id"], status="terminated", user_id="a", workdir=station)
    assert "run_link_mismatch" in workflows(station)[1]
    fact = digest(["data", form["draft_id"], current, "a", form["revision"]])
    assert workflows(station, decisions=frozenset({("delete", fact)}))[1] == set()


def test_template_save_publish_interruption_and_clean_install(station, monkeypatch):
    install = station.parent / "templates"
    install.mkdir()
    release = _files(install)
    monkeypatch.setattr(Templates, "template_root", staticmethod(lambda: install))
    with Control(station).hold(create=True) as c:
        form = pair(station)
        key = form["draft_id"]
        form = Draft.transition(key, status="saved", workdir=station, user_id="a")
        assert "saved_template_missing" in workflows(station)[1]
        form["saved_template"] = {**DEMO, "metadata": {
            "private": True, "source_draft_id": key, "owner_user_id": "a",
            "source_run_id": form["source_run_id"], "publication_state": "draft",
        }}
        Draft._write(form, station)
        publication = dict(form["saved_template"])
        publication["metadata"] = {**publication["metadata"], "publication_state": "published"}
        Templates.save_template(publication)
        with pytest.raises(FileExistsError):
            Templates.save_template(publication)
        capture(c, freeze=False, extra={"templates": install})
        assert "template_link_mismatch" in inspect_snapshot(c, list(c.scope["snapshots"])[0])["issues"]
        Draft.transition(key, status="published", workdir=station, user_id="a")
        assert "template_link_mismatch" in workflows(station, published={})[1]
        assert template_difference(install, release)["quarantine"]
        capture(c, freeze=True, extra={"templates": install})
        assert inspect_snapshot(c)["issues"] == []
        restored = restore_copy(c, station.parent / "copy")
        assert _files(restored / "templates") == _files(install)
        assert workflows(restored / "data", published={})[1] == {"template_link_mismatch"}


@pytest.fixture
def personal(station, monkeypatch):
    # Only the public in-tree package is used. This is not the isolated C4 install.
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "packages/artifact-sdk/src"))
    from tcode_artifacts.server import _Store
    from tcode_artifacts.personal_tokens import PersonalTokens

    root = station.parent / "sdk"
    credentials = PersonalTokens(root)
    identity = _Store(root / ".personal-service", "service-one", 1024, 8192)
    owners = []
    for account in ("active", "revoked", "offline"):
        owner = credentials.owner(credentials.manage("issue", account))
        owners.append(owner)
        store = _Store(root / ".personal-files" / owner, identity.service_id, 1024, 8192)
        store.upload(io.BytesIO(account.encode()), "result", named_path="result")
    credentials.manage("revoke", "revoked")
    return root, credentials, owners


@pytest.mark.parametrize("fault", ["none", "blob", "named", "missing", "identity", "unregistered", "staging"])
def test_sdk_every_owner_including_revoked_and_never_reopened(station, personal, fault):
    root, _, owners = personal
    extra = {"sdk": root}
    with Control(station).hold(create=True) as c:
        early = capture(c, freeze=False, extra=extra)
        info = inspect_snapshot(c, early)
        assert info["issues"] == []
        assert info["counts"]["personal_owners"] == info["counts"]["artifacts"] == 3
        target = root / ".personal-files" / owners[1]
        if fault == "blob":
            next(target.glob("art-*")).unlink()
        elif fault == "named":
            (target / "files/result").unlink()
            (target / "files/result").write_bytes(b"changed")
        elif fault == "identity":
            with closing(sqlite3.connect(target / "artifacts.sqlite3")) as db, db:
                db.execute("UPDATE identity SET id='different'")
        elif fault == "missing":
            shutil.rmtree(target)
        elif fault == "unregistered":
            (target / "art-unknown").touch()
        elif fault == "staging":
            (target / ".named-wip").mkdir()
        before = _files(root)
        capture(c, freeze=True, extra=extra)
        copy = restore_copy(c, station.parent / "candidate")
        assert before == _files(root)
        if fault == "none":
            assert inspect_snapshot(c)["issues"] == []
            assert verified(c)[1]["inventory"]["owners"]["sdk"] == sorted(owners)
            for key, value in zip(owners, ["active", "revoked", "offline"]):
                restored = copy / "sdk/.personal-files" / key / "files/result"
                assert restored.read_text() == value
                assert not restored.stat().st_mode & 0o222
        else:
            assert inspect_snapshot(c)["issues"]
            with pytest.raises(Blocked, match="unverified_boundary"):
                Recovery(c).check_copy(copy)


def test_absent_sdk_owner_needs_independent_evidence(station, personal):
    root, auth, _ = personal
    owner = auth.owner(auth.manage("issue", "unused"))
    with Control(station).hold(create=True) as c:
        early = capture(c, freeze=False, extra={"sdk": root})
        assert "owner_store_unconfirmed" in inspect_snapshot(c, early)["issues"]
        fact = digest(["unused", "sdk", "service-one", owner])
        c.change(action=("issuer", "no-activity", "decision", "confirmed", fact))
        capture(c, freeze=True, extra={"sdk": root})
        assert inspect_snapshot(c)["counts"]["unused_owners_confirmed"] == 1
        assert not inspect_snapshot(c)["issues"]


def test_user_databases_and_sdk_objects_keep_exact_bytes(station, personal):
    from tcode_artifacts.server import _Store

    root, _, owners = personal
    folder = root / ".personal-files" / owners[0]
    store = _Store(folder, "service-one", 65536, 131072)
    with Control(station).hold(create=True) as c:
        upload = station / "workdirs/org/a/demo/upload"
        upload.mkdir(parents=True)
        database = upload / "input.sqlite"
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("CREATE TABLE marker(value)")
            db.execute("INSERT INTO marker VALUES ('preserve-the-digest')")
        payload = database.read_bytes()
        store.upload(io.BytesIO(payload), "experiment.sqlite", named_path="folder/experiment.sqlite")
        (upload / "notes.sqlite").write_bytes(b"not a TCode database")
        (upload / "input.sqlite-wal").write_bytes(b"opaque user bytes")
        before = _files(upload)
        sdk = _files(folder / "files")
        capture(c, freeze=True, extra={"sdk": root})
        assert inspect_snapshot(c)["issues"] == []
        copy = restore_copy(c, station.parent / "verified-copy")
        assert _files(copy / "data" / upload.relative_to(station)) == before == _files(upload)
        assert _files(copy / "sdk" / folder.relative_to(root) / "files") == sdk
        assert (copy / "sdk" / folder.relative_to(root) / "files/folder/experiment.sqlite").read_bytes() == payload


@pytest.mark.parametrize("name", ["auth.sqlite", "feishu-cli_x.lock.sqlite", "random.lock.sqlite"])
def test_unknown_or_orphaned_empty_db_is_not_a_lock(station, name):
    with Control(station).hold(create=True) as c:
        (station / ".tcode").mkdir()
        (station / ".tcode" / name).touch()
        with pytest.raises(Blocked, match="unrecognized_database_or_log"):
            capture(c, freeze=True)
        assert c.state["admission"] == "closed"
