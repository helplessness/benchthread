"""K01/K10. Configuration, real startup scanners and synthetic recovery points."""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import os
import sqlite3
from contextlib import closing
from itertools import islice
from types import SimpleNamespace

import pytest

from tcode_agent.evidence.store import EvidenceRecord, EvidenceStore
from tcode_agent.maintenance.guard import Control
from tcode_agent.maintenance.paths import Blocked
from tcode_agent.maintenance.snapshot import (
    _files, capture, immutable, inspect_snapshot, restore_copy, verified,
)
from tcode_agent.research import (
    ResearchContinuationStore as Continue, ResearchEventStore as Journal,
    ResearchMaintenanceRunner as Runner, ResearchPackRecoveryManager as Recover,
    load_research_settings as settings,
)
from tcode_agent.research.experience_store import ResearchExperienceStore
from tcode_agent.research.pack_import_store import ResearchPackImportStore as Imports

OWNER = dict(tenant_id="org", user_id="alice", workspace_id="scope")
FLAGS = {
    "ENABLED": "000000", "JOURNAL_ENABLED": "000000", "ATTRIBUTION_ENABLED": "000000",
    "ATTRIBUTION_SHADOW_MODE": "000000", "ACTIVITIES_ENABLED": "101111",
    "EXPERIENCE_PROJECTION_ENABLED": "101111", "TOPICS_ENABLED": "010000",
    "EPISODES_ENABLED": "110000", "KNOWLEDGE_LINKS_ENABLED": "110001",
    "PACK_ENABLED": "111001", "PACK_IMPORT_ENABLED": "111101",
    "CHECKPOINTS_ENABLED": "111110", "RESUME_CONTEXT_ENABLED": "111110",
}


def flags():
    config = settings()
    fields = ("topics", "experience_projection", "knowledge_links", "research_pack",
              "research_pack_import", "resume_context")
    return "".join("1" if getattr(config, field + "_active") else "0" for field in fields)


def test_k01_configuration_reference_and_removing_each_dependency(station, monkeypatch):
    assert flags() == "000000"
    monkeypatch.setenv("TCODE_RESEARCH_ENABLED", "true")
    assert flags() == "000000"
    for name in FLAGS:
        monkeypatch.setenv("TCODE_RESEARCH_" + name, "true")
    assert flags() == "111111"
    for name, expected in FLAGS.items():
        with monkeypatch.context() as one:
            one.setenv("TCODE_RESEARCH_" + name, "false")
            assert flags() == expected, name
        assert flags() == "111111"
    assert not station.exists()


def paths(root):
    config = settings()
    return [method(root) for method in (config.database_path, config.dead_letter_path,
                                        config.research_pack_root, config.research_pack_import_path)]


def test_k01_root_required_and_absolute_override_collisions_identified(station, monkeypatch):
    elsewhere = station.parent / "cwd"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    monkeypatch.delenv("TCODE_WORKDIR")
    for call in (lambda: paths(None), lambda: paths(""), lambda: EvidenceStore.evidence_path(),
                 lambda: Journal.db_path(), lambda: Recover(**OWNER, workdir="")):
        with pytest.raises(Blocked, match="root_required"):
            call()
    a, b = station / "a", station / "b"
    for name in ["STORE_ROOT", "PACK_EXPORT_ROOT", "PACK_IMPORT_ROOT"]:
        with monkeypatch.context() as override:
            key = "TCODE_RESEARCH_" + name
            override.setenv(key, "relative")
            assert all(p.is_relative_to(a) for p in paths(a))
            assert set(paths(a)).isdisjoint(paths(b))
            override.setenv(key, str(station.parent / "shared"))
            assert len(set(paths(a)) & set(paths(b))) == (4 if name == "STORE_ROOT" else 1)
    assert not station.exists() and not list(elsewhere.iterdir())


def seed(root):
    db = Journal.ensure_initialized(str(root))
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("""INSERT INTO research_continuations
            (continuation_id,tenant_id,user_id,workspace_id,research_id,status,max_runs,max_minutes,
             idempotency_key,created_at,updated_at)
            VALUES('ongoing','org','alice','scope','study','running',2,60,'request','now','now')""")
    Imports.create_inspection(
        **OWNER, workdir=str(root), pack_id="sample", schema_version="1",
        archive_name="test.zip", staged_path="test.zip", archive_sha256="0" * 64,
        archive_size=1, source_manifest={}, inspection_report={}, compatibility_report={},
        expires_at="2100-12-01T00:00:00+00:00",
    )
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE research_pack_imports SET status='importing'")
    return db


@pytest.mark.parametrize("mode", ["web", "desktop"])
@pytest.mark.parametrize("value", ["", "0", "1"])
@pytest.mark.parametrize("existing", [False, True])
def test_research_disabled_even_with_residual_state(station, monkeypatch, mode, value, existing):
    app = importlib.import_module("tcode_agent.server.app")
    from tcode_agent.server import workflow_api

    root = station / "workdirs/org/alice/scope"
    root.mkdir(parents=True)
    if existing:
        seed(root)
    monkeypatch.setenv("TCODE_RESEARCH_ENABLED", "false")
    if value:
        monkeypatch.setenv("TCODE_RESEARCH_PACK_IMPORT_RECOVERY_ENABLED", value)
        monkeypatch.setenv("TCODE_RESEARCH_CONTINUATION_ENABLED", value)
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1" if mode == "desktop" else "0")
    assert settings().research_pack_import_recovery_enabled == (value != "0")
    monkeypatch.setattr(app.ServerState, "_workdir", str(station))
    monkeypatch.setattr(app.SessionSQLiteStore, "list_workspace_metadata",
                        staticmethod(lambda *_: [{"workdir": str(root)}]))
    calls = []
    old = _files(root)
    assert Continue.advance_all(str(root)) == []
    assert Recover(**OWNER, workdir=str(root)).run().interrupted_imports == 0
    monkeypatch.setattr(Continue, "advance_all", staticmethod(lambda *a: calls.append("advance")))
    monkeypatch.setattr(Recover, "run", lambda *a, **kw: calls.append("recover"))
    asyncio.run(app._run_research_startup_maintenance())
    Runner.run([SimpleNamespace(**OWNER, workdir=str(root))])
    assert workflow_api.recover_desktop_workflows_on_startup(str(station)) == 0
    assert calls == []
    assert old == _files(root)


@pytest.mark.parametrize("operation", ["import", "continue", "paused"])
def test_only_enabled_recovery_branch_runs_once(station, monkeypatch, operation):
    app = importlib.import_module("tcode_agent.server.app")
    from tcode_agent.server import workflow_api

    root = station / "workdirs/org/alice/scope"
    seed(root)
    monkeypatch.setattr(app.ServerState, "_workdir", str(station))
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    monkeypatch.setenv("TCODE_RESEARCH_ENABLED", "true")
    monkeypatch.setenv("TCODE_RESEARCH_JOURNAL_ENABLED", "false")
    monkeypatch.setenv("TCODE_RESEARCH_PACK_IMPORT_RECOVERY_ENABLED", str(operation != "continue"))
    monkeypatch.setenv("TCODE_RESEARCH_CONTINUATION_ENABLED", str(operation != "import"))
    if operation == "paused":
        monkeypatch.setenv("TCODE_SITE_PROFILE", "chat")
    calls = []
    monkeypatch.setattr(app.SessionSQLiteStore, "list_workspace_metadata",
                        staticmethod(lambda *_: [{"workdir": str(root)}] * 2))
    monkeypatch.setattr(Recover, "run", lambda *a, **kw: calls.append("import"))
    monkeypatch.setattr(Continue, "advance", staticmethod(lambda *a, **kw: calls.append("continue")))
    asyncio.run(app._run_research_startup_maintenance())
    workflow_api.recover_desktop_workflows_on_startup(str(station))
    assert calls == ([] if operation == "paused" else [operation])


def test_k01_scanner_restart_crosses_1000_without_duplicates_or_aliases(station, monkeypatch):
    app = importlib.import_module("tcode_agent.server.app")
    from tcode_agent.server.workdirs import managed_workspace_paths

    monkeypatch.setattr(app.ServerState, "_workdir", str(station))
    monkeypatch.setenv("TCODE_RESEARCH_ENABLED", "1")
    monkeypatch.setenv("TCODE_RESEARCH_JOURNAL_ENABLED", "0")
    monkeypatch.setenv("TCODE_RESEARCH_STORE_ROOT", "relative")
    monkeypatch.setenv("TCODE_RESEARCH_PACK_IMPORT_RECOVERY_ENABLED", "1")
    base = station / "workdirs/org/alice"
    expected = [base / ("ws%04d" % i) for i in range(1001)]
    for path in expected:
        db = settings().database_path(str(path))
        db.parent.mkdir(parents=True)
        db.touch()  # Discovery marker only. The counter must never call SQLite on this file.
    (base.parent / "alias").symlink_to(base, target_is_directory=True)
    first = list(islice(managed_workspace_paths(str(station)), 1000))
    marker = first[-1].relative_to(station / "workdirs").as_posix()
    last = list(managed_workspace_paths(str(station), after=marker))
    assert first + last == expected
    visited = []
    monkeypatch.setattr(Recover, "run", lambda self, **kw: visited.append(self.workdir))
    asyncio.run(app._run_research_startup_maintenance())
    assert visited == expected


def test_k10_latest_research_assets_not_early_copy(station):
    from tcode_agent.session import SessionEventStore, SessionSQLiteStore
    with Control(station).hold(create=True) as control:
        root = station / "workdirs/org/alice/scope"
        root.mkdir(parents=True)
        db = seed(root)
        file = root / "sample"
        file.write_bytes(b"early")
        early = capture(control, freeze=False)
        file.write_bytes(b"latest")
        EvidenceStore.add(EvidenceRecord("e-test", "note", "title", "last result"), str(root))
        item, _ = ResearchExperienceStore.append(
            **OWNER, kind="lesson", title="last", summary="measured", occurred_at="2026-01-01T00:00:00Z",
            evidence_ids=["e-test"], workdir=str(root),
        )
        session = dict(**OWNER, workdir=str(root), id="s1", messages=[], title="proof",
                       metadata={"evidence_id": "e-test", "experience_id": item.experience_id})
        SessionEventStore.record_snapshot("s1", snapshot=session, owner=OWNER)
        SessionSQLiteStore.upsert(session)
        capture(control, freeze=True)
        assert not inspect_snapshot(control, early)["boundary_match"]
        assert inspect_snapshot(control)["issues"] == []
        restored = restore_copy(control, station.parent / "latest") / "data"
        sealed, manifest = verified(control)

        def modified():
            return {p: p.stat().st_mtime_ns for p in restored.parent.rglob("*")}

        before = modified()
        copy = restored / root.relative_to(station)
        assert (copy / "sample").read_bytes() == b"latest"
        with immutable(restored / db.relative_to(station)) as frozen:
            row = frozen.execute("SELECT * FROM research_experience_items WHERE experience_id=?",
                                 (item.experience_id,)).fetchone()
            assert tuple(row[k] for k in OWNER) == tuple(OWNER.values())
            assert row["summary"] == "measured"
            assert frozen.execute("SELECT status FROM research_continuations").fetchone()[0] == "running"
        assert SessionEventStore.project("s1", workdir=restored)["session"]["metadata"] == session["metadata"]
        with immutable(EvidenceStore.evidence_path(str(copy))) as evidence:
            row = evidence.execute(
                "SELECT evidence_id, payload_json FROM evidence_records WHERE evidence_id=?", ("e-test",)
            ).fetchone()
            assert EvidenceStore._record_from_row(row).content == "last result"
        assert modified() == before
        assert _files(restored.parent) == manifest["files"]

        # A normal first open can initialize search indexes. Never do that on R0 evidence.
        normal = restore_copy(control, station.parent / "writable") / "data"
        assert EvidenceStore.get("e-test", str(normal / root.relative_to(station))).content == "last result"
        assert _files(restored.parent) == manifest["files"]
        (sealed / "data" / db.relative_to(station)).unlink()
        with pytest.raises(Blocked, match="snapshot_incomplete"):
            inspect_snapshot(control)
