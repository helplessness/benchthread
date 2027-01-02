"""R2 migration, rollback boundaries, external journal and original WAL state."""
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from tcode_agent.maintenance.guard import Control
from tcode_agent.maintenance.paths import Blocked
from tcode_agent.maintenance.snapshot import _files, capture, immutable, restore_copy, verified
from tcode_agent.research import ResearchEventStore as Journal, schema
from tcode_agent.research.autonomy import Autonomy, ControlStore, UpdateAutonomy
from tcode_agent.research.decision_models import TrackQuestion
from tcode_agent.research.decision_service import DecisionService


def old(db):
    db.row_factory = sqlite3.Row
    db.executescript(schema._SCHEMA_SQL)
    db.execute("INSERT INTO research_schema_meta VALUES ('schema_version','27')")
    db.execute("""INSERT INTO research_projects
               (research_id,schema_version,tenant_id,user_id,workspace_id,title,created_at,updated_at,idempotency_key)
               VALUES('study',1,'org','alice','lab','study','then','now','original')""")
    db.execute("""INSERT INTO research_hypotheses
               (hypothesis_id,tenant_id,user_id,workspace_id,research_id,statement,status,created_at,updated_at)
               VALUES('h','org','alice','lab','study','before','testing','then','now')""")
    db.execute("""INSERT INTO research_experiments
               (experiment_id,tenant_id,user_id,workspace_id,research_id,hypothesis_id,workflow_run_id,
                title,created_at,updated_at,input_artifacts_json)
               VALUES('e','org','alice','lab','study','h','old-run','test','then','now','[{"sha256":"abc"}]')""")
    db.execute("""INSERT INTO research_continuations
               (continuation_id,tenant_id,user_id,workspace_id,research_id,status,max_runs,max_minutes,
                runs_started,tokens_used,idempotency_key,created_at,updated_at)
               VALUES('old-period','org','alice','lab','study','running',4,60,2,124,'k','then','now')""")


def test_C15_C16_N15_external_wal_latest_restore_copy_upgrade_twice(station, monkeypatch):
    external = station.parent / "outside"
    external.mkdir()
    monkeypatch.setenv("TCODE_RESEARCH_STORE_ROOT", str(external))
    monkeypatch.setenv("TCODE_RESEARCH_ENABLED", "true")
    monkeypatch.setenv("TCODE_RESEARCH_DECISION_MODE", "suggest")
    with Control(station).hold(create=True) as control:
        folder = station / "workdirs/org/alice/lab"
        folder.mkdir(parents=True)
        db = Journal.db_path(str(folder))
        with closing(sqlite3.connect(db, isolation_level=None)) as source:
            old(source)
            source.execute("PRAGMA journal_mode=WAL")
            source.execute("PRAGMA wal_autocheckpoint=0")
            source.execute("UPDATE research_continuations SET tokens_used=867")
            assert Path(str(db)+"-wal").stat().st_size > 32
            (folder / "artifact").write_text("fresh")
            with pytest.raises(Blocked, match="external_root_required"):
                capture(control, freeze=False)
            capture(control, freeze=True, extra={"external-research": external})
            assert schema.schema_version(source) == 27
            sealed, _ = verified(control)
            before = _files(sealed)
            restored = restore_copy(control, station.parent / "copy")
            copy = restored / "external-research" / db.name
            root = restored / "data"
            workspace = root / folder.relative_to(station)
            assert (workspace / "artifact").read_text() == "fresh"
            with immutable(copy) as archive:
                assert schema.schema_version(archive) == 27
                assert archive.execute("SELECT tokens_used FROM research_continuations").fetchone()[0] == 867
                with pytest.raises(sqlite3.OperationalError):
                    archive.execute("UPDATE research_continuations SET tokens_used=0")
            monkeypatch.setenv("TCODE_RESEARCH_STORE_ROOT", str(copy.parent))
            monkeypatch.setenv("TCODE_WORKDIR", str(root))
            with closing(sqlite3.connect(copy, isolation_level=None)) as trial:
                trial.row_factory = sqlite3.Row
                for _ in range(2):
                    schema.initialize_schema(trial)
                    row = trial.execute("SELECT * FROM research_continuations").fetchone()
                    assert [row[k] for k in ("continuation_id", "status", "runs_started", "tokens_used", "phase",
                                               "plan_revision")] == ["old-period", "running", 2, 867, "legacy", 0]
                    current = trial.execute("SELECT * FROM research_experiments").fetchone()
                    assert current["workflow_run_id"] == "old-run"
                    assert json.loads(current["input_artifacts_json"])[0]["sha256"] == "abc"
                    assert not trial.execute("SELECT 1 FROM research_questions").fetchall()
                    assert not trial.execute("PRAGMA foreign_key_check").fetchall()
                    assert trial.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            account = ControlStore(root, "org", "alice")
            assert not account.view()["enabled"] and account.preferences("reminder")[0].mode == "silent"
            assert not account.path.exists()
            assert before == _files(sealed)
            assert schema.schema_version(source) == 27


def test_C16_abort_upgrade_and_malformed_version_retry(tmp_path):
    path = tmp_path / "upgrade.db"
    with closing(sqlite3.connect(path, isolation_level=None)) as conn:
        old(conn)
        def interrupt(code, arg, *_):
            if code == sqlite3.SQLITE_CREATE_TABLE and arg == "research_decision_inputs":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        conn.set_authorizer(interrupt)
        with pytest.raises(sqlite3.DatabaseError):
            schema.initialize_schema(conn)
        conn.set_authorizer(None)
        assert schema.schema_version(conn) == 27 and not conn.in_transaction
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='research_questions'").fetchone()
        assert "generation" not in {r[1] for r in conn.execute("PRAGMA table_info(research_continuations)")}
        conn.execute("DELETE FROM research_schema_meta")
        schema.initialize_schema(conn)
        assert schema.schema_version(conn) == schema.SCHEMA_VERSION and not conn.execute("PRAGMA foreign_key_check").fetchall()
        conn.execute("UPDATE research_schema_meta SET value='future'")
        with pytest.raises(ValueError):
            schema.initialize_schema(conn)
        assert conn.execute("SELECT value FROM research_schema_meta").fetchone()[0] == "future"


def test_C16_sqlite_full_during_upgrade_is_rollback_safe(tmp_path):
    # SQLite's page limit generates a real SQLITE_FULL without filling the host disk.
    path = tmp_path / "limited.db"
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        old(db)
        db.execute("UPDATE research_continuations SET status='paused',stop_reason='input_version_changed'")
        previous = dict(db.execute("SELECT * FROM research_continuations").fetchone())
        pages = db.execute("PRAGMA page_count").fetchone()[0]
        assert db.execute(f"PRAGMA max_page_count={pages}").fetchone()[0] == pages
        with pytest.raises(sqlite3.DatabaseError) as failure:
            schema.initialize_schema(db)
        assert failure.value.sqlite_errorcode == sqlite3.SQLITE_FULL
        assert not db.in_transaction and schema.schema_version(db) == 27
        assert dict(db.execute("SELECT * FROM research_continuations").fetchone()) == previous
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='research_questions'").fetchone()
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.row_factory = sqlite3.Row
        schema.initialize_schema(db)
        schema.initialize_schema(db)
        restored = dict(db.execute("SELECT * FROM research_continuations").fetchone())
        assert all(restored[k] == v for k, v in previous.items())
        assert schema.schema_version(db) == schema.SCHEMA_VERSION and db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


@pytest.mark.upgrade_snapshot
@pytest.mark.skipif(not os.getenv("RESEARCH_COMPAT_ROOT"), reason="needs the sealed R0 source tree")
def test_C16_restore_a_separate_v27_copy_with_real_prior_service(station, monkeypatch, child):
    """Keep a post-upgrade snapshot and point R0 only at a restored v27 tree."""
    prior = Path(os.environ["RESEARCH_COMPAT_ROOT"]).resolve()
    assert (prior / "tcode_agent/research/schema.py").is_file()
    monkeypatch.setenv("TCODE_RESEARCH_ENABLED", "true")
    monkeypatch.setenv("TCODE_RESEARCH_DECISION_MODE", "suggest")
    rel = Path("workdirs/org/alice/lab")
    with Control(station).hold(create=True) as control:
        folder = station / rel
        folder.mkdir(parents=True)
        file = Journal.db_path(str(folder))
        file.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(file, isolation_level=None)) as conn:
            old(conn)
            conn.execute("""UPDATE research_continuations SET status='paused',stop_reason='input_version_changed',
                          final_summary='completed original result'""")
        snapshot = capture(control, freeze=True)
        sealed, _ = verified(control, snapshot)
        original = _files(sealed)
        trial = restore_copy(control, station.parent / "checkout", snapshot) / "data"
        archived = restore_copy(control, station.parent / "rollback", snapshot) / "data"
        assert trial != archived and original == _files(sealed)
        assert not ControlStore(archived, "org", "alice").path.exists()

    monkeypatch.setenv("TCODE_WORKDIR", str(trial))
    assert trial.parent.parent == station.parent and trial.name == "data"
    with Control(trial).hold(create=True, adopt=True) as control:
        changed = trial / file.relative_to(station)
        with closing(sqlite3.connect(changed, isolation_level=None)) as conn:
            conn.row_factory = sqlite3.Row
            schema.initialize_schema(conn)
            assert schema.schema_version(conn) == schema.SCHEMA_VERSION
        app = DecisionService(tenant_id="org", user_id="alice", workspace_id="lab",
                              workdir=str(trial / rel), research_id="study")
        q = app.track(TrackQuestion(text="Follow up?", purpose="restore test", operation_id="restore"))["question"]
        account = ControlStore(trial, "org", "alice")
        account.change(UpdateAutonomy(action="preview", expected_revision=0, operation_id="save",
                                      settings=Autonomy(frequency="normal")))
        capture(control, freeze=True)
        saved = restore_copy(control, station.parent / "delta") / "data"
        with immutable(saved / file.relative_to(station)) as updated:
            assert schema.schema_version(updated) == schema.SCHEMA_VERSION
            assert updated.execute("SELECT question_id FROM research_questions").fetchone()[0] == q["question_id"]
            assert updated.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert not updated.execute("PRAGMA foreign_key_check").fetchall()
        assert not ControlStore(saved, "org", "alice").view()["enabled"]
        assert original == _files(sealed)

    path = archived / file.relative_to(station)
    with immutable(path) as copy:
        assert schema.schema_version(copy) == 27
    result = child(str(prior), str(path), str(archived / rel), env={"TCODE_WORKDIR": str(archived),
                   "TCODE_RESEARCH_DECISION_MODE": "off"}, cwd=prior, code=r"""
import sys, sqlite3
from pathlib import Path
from fastapi import FastAPI
from fastapi.testclient import TestClient
from tcode_agent.server import research_api
from tcode_agent.research import ResearchContinuationStore as Old
from tcode_agent.research.experiment_store import ResearchExperimentStore as Experiments
from tcode_agent.research import ResearchEventStore as Journal
prior, db, folder = map(Path, sys.argv[1:])
assert Path(research_api.__file__).resolve().is_relative_to(prior)
assert Journal.db_path(str(folder)).resolve() == db.resolve()
with sqlite3.connect(db.as_uri()+"?mode=ro",uri=True) as conn:
    assert conn.execute("SELECT value FROM research_schema_meta WHERE key='schema_version'").fetchone()[0] == '27'
    assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='research_questions'").fetchone()
kw = dict(tenant_id="org",user_id="alice",workspace_id="lab",workdir=str(folder))
policy=Old.get("study", **kw)
assert (policy.continuation_id,policy.status,policy.stop_reason)==('old-period','paused','input_version_changed')
assert (policy.tokens_used,policy.runs_started,policy.final_summary)==(124,2,'completed original result')
assert Experiments.get_experiment("e", **kw).workflow_run_id == 'old-run'
app=FastAPI()
app.include_router(research_api.router)
with TestClient(app) as api:
    assert api.get("/api/research/autonomy").status_code == 404
    assert api.patch("/api/research/autonomy",json={"action":"enable"}).status_code == 404
print("R0/v27 read original policy, stop reason, counts, result, run; new settings unsupported")
""")
    print(result.stdout.strip())
    assert original == _files(sealed)
    with immutable(path) as copy:
        assert schema.schema_version(copy) == 27
    with immutable(saved / file.relative_to(station)) as retained:
        assert schema.schema_version(retained) == schema.SCHEMA_VERSION
        assert retained.execute("SELECT count(*) FROM research_questions").fetchone()[0] == 1


@pytest.mark.upgrade_snapshot
@pytest.mark.parametrize("source_env,version", [
    pytest.param(source, version, id=f"{case}-v{version}",
                 marks=pytest.mark.skipif(not os.getenv(source), reason=f"requires the captured v{version} program"))
    for case, source, version in (
        ("R6", "RESEARCH_R4_ROOT", 28),
        ("H41", "RESEARCH_R8_ROOT", 29),
        ("R13_01_R16_16", "RESEARCH_R12_ROOT", 30),
        ("R17_01_13_R19_14", "RESEARCH_R16_ROOT", 32),
        ("R21_02_R22_07_R24_08", "RESEARCH_R20_ROOT", 33),
    )
])
def test_upgrade_restore_and_retained_copy(station, monkeypatch, child, source_env, version):
    """All programs and paths are disposable. Retain the upgraded tree and use a different restored copy."""
    old_program=Path(os.environ[source_env]).resolve()
    current=Path(__file__).resolve().parents[2]
    monkeypatch.setenv("TCODE_RESEARCH_ENABLED","true")
    monkeypatch.setenv("TCODE_RESEARCH_DECISION_MODE","suggest")
    station.mkdir(parents=True,exist_ok=True)
    script=r"""
import os,sys,asyncio,sqlite3,json
from pathlib import Path
from tcode_agent.session.manager import SessionManager
from tcode_agent.research import ResearchEventStore as Journal,ResearchTopicStore,schema,questions
from tcode_agent.research.autonomy import ControlStore,UpdateAutonomy,Autonomy
from tcode_agent.research.decision_service import DecisionService
from tcode_agent.research.decision_models import TrackQuestion,Material
phase,program,previous,current_version=sys.argv[1:]
previous=int(previous)
assert Path(schema.__file__).resolve().is_relative_to(Path(program))
upgraded = phase in ("change","retained")
assert schema.SCHEMA_VERSION==(int(current_version) if upgraded else previous)
root=Path(os.environ["TCODE_WORKDIR"])
folder=root/"workdirs/org/alice/lab"
folder.mkdir(parents=True,exist_ok=True)
path=Journal.db_path(str(folder))
owner=dict(tenant_id="org",user_id="alice",workspace_id="lab")
kw=dict(**owner,workdir=str(folder))
if phase=="reject":
    try:
        with sqlite3.connect(path.as_uri()+"?mode=ro",uri=True) as db:
            schema.schema_version(db)
    except ValueError:
        print("prior program rejected upgraded DB at the read boundary")
    else:
        raise AssertionError("prior program must refuse the upgraded DB")
    sys.exit(0)
account=ControlStore(root,"org","alice")
if phase=="initial":
    pid=ResearchTopicStore.ensure_project(title=f"Isolated v{previous} project",**kw)[0].research_id
    app=DecisionService(research_id=pid,**kw)
    q=app.track(TrackQuestion(operation_id="original",text="Confirm calibration?",purpose="rollback"))["question"]
    app.save_input(Material(operation_id="evidence",expected_revision=1,question_id=q["question_id"],
                   kind="fact",field="drift",value="increase",source="reading",intent="evaluate"))
    asyncio.run(SessionManager.create(session_id="r6-check",title=f"v{previous}",metadata=dict(research_id=pid,
          goal_mode=dict(id="g",revision=6,status="paused",objective="measure drift")),**kw))
    account.change(UpdateAutonomy(action="preview",operation_id="preview",expected_revision=0,
                                  settings=Autonomy(frequency="low")))
    (folder/"measurement.txt").write_text("source-v1")
elif phase=="change":
    # The browser may open any of the optional tabs before the first v30 write.
    from tcode_agent.research import method_reviews, discovery, execution, provenance, handoff
    for flag in ("ATTRIBUTION", "TOPICS", "EPISODES", "KNOWLEDGE_LINKS", "PACK"):
        os.environ["TCODE_RESEARCH_"+flag+"_ENABLED"]="true"
    pid=SessionManager.get_all_sync(**owner)["r6-check"].metadata["research_id"]
    s=DecisionService(**kw,research_id=pid).store
    def snapshot():
        with sqlite3.connect(path.as_uri()+"?mode=ro",uri=True) as db:
            assert schema.schema_version(db)==previous
            return list(db.iterdump())
    before=snapshot()
    from tcode_agent.research import history_findings
    assert not history_findings.overview(s)["enabled"]
    qid=questions.list_questions(s)["items"][0]["question_id"]
    with s.transaction() as db:
        original_input=s.one(db,"research_decision_inputs","1")["input_id"]
    assert execution.view(s)["preference"]["mode"]=="ask"
    assert not method_reviews.view(s,qid)["trial"]
    assert not discovery.view(s,qid)["active"]
    assert not provenance.trace(s,original_input)["review"]
    assert not handoff.history(s)["items"]
    assert handoff.preview(s,handoff.Choose(questions=[qid]))["preview_digest"]
    assert snapshot()==before
    Journal.ensure_initialized(str(folder))
    Journal.ensure_initialized(str(folder))
assert (folder/"measurement.txt").read_text()=="source-v1"
goal=SessionManager.get_all_sync(**owner)["r6-check"].metadata
assert goal["goal_mode"]["revision"]==6 and goal["goal_mode"]["status"]=="paused"
app=DecisionService(**kw,research_id=goal["research_id"])
if phase=="change":
    from tcode_agent.research.method_reviews import run,Review
    from tcode_agent.research.execution import view
    card=view(app.store)
    assert not card["offers"] and not list(folder.rglob("wf-study-*"))
    q=questions.list_questions(app.store)["items"][0]
    run(app.store,Review(step="review",confirm=True,question_id=q["question_id"],expected_revision=1,
                        operation_id="blind"))
    app.track(TrackQuestion(operation_id="appended",text="Fresh v30 work?",purpose="delta"))
items=questions.list_questions(app.store)["items"]
assert len(items)==(2 if upgraded else 1)
original=items[-1]
assert original["text"]=="Confirm calibration?" and original["decision"]["action"]=="REVIEW"
assert not account.view()["enabled"] and account.preferences()[2]["frequency"]=="low"
with sqlite3.connect(path.as_uri()+"?mode=ro",uri=True) as db:
    assert schema.schema_version(db)==schema.SCHEMA_VERSION
    assert db.execute("PRAGMA integrity_check").fetchone()[0]=="ok" and not db.execute("PRAGMA foreign_key_check").fetchall()
    if schema.SCHEMA_VERSION>=30:
        for name in ("sources","progress","checks"):
            assert not db.execute("SELECT 1 FROM research_history_"+name).fetchone()
        assert not any(isinstance(v,dict) and "history" in v for v in account.preferences()[3].values())
        assert db.execute("SELECT count(*) FROM research_review_notes").fetchone()[0]==(2 if upgraded else 0)
        if upgraded:
            for name in ("research_job_links", "research_history_terms", "research_followups"):
                assert not db.execute("SELECT 1 FROM " + name).fetchone()
    elif previous<29:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='research_review_notes'").fetchone()
print(json.dumps([phase,schema.SCHEMA_VERSION,len(items),original["question_id"],original["decision"]["decision_id"]]))
"""
    def phase(name,program=old_program):
        result=child(name,str(program),str(version),str(schema.SCHEMA_VERSION),cwd=program,code=script)
        print(result.stdout.strip())
        if name!="reject":
            return json.loads(result.stdout.strip().splitlines()[-1])[3:]
    reference=phase("initial")
    with Control(station).hold(create=True,adopt=True) as control:
        backup=capture(control,freeze=True)
        sealed,_=verified(control,backup)
        pristine=_files(sealed)
        returned=restore_copy(control,station.parent/"before",backup)/"data"
        assert reference==phase("change",current)
        phase("reject")
        after=capture(control,freeze=True)
        retained=restore_copy(control,station.parent/"after",after)/"data"
        assert _files(sealed)==pristine
    # Root-scoped records need the original path. Here only the temporary lab is exchanged.
    # The actual application, sealed backup and saved v30 directory are never overwritten.
    assert station.parent==returned.parent.parent==retained.parent.parent
    station.rename(station.parent/"offline-v30")
    returned.rename(station)
    assert reference==phase("rollback")
    station.rename(station.parent/f"read-v{version}")
    retained.rename(station)
    assert reference==phase("retained",current)
    assert _files(sealed)==pristine
