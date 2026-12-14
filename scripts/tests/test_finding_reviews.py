from contextlib import closing
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tcode_agent.evidence import EvidenceStore, build_evidence_record
from tcode_agent.research.experiment_store import ResearchExperimentStore
from tcode_agent.research.schema import SCHEMA_VERSION, initialize_schema
from tcode_agent.research.store import ResearchEventStore
from tcode_agent.research.topic_store import ResearchTopicStore
from tcode_agent.server import research_api
from tcode_agent.session.manager import Session


@pytest.fixture
def review(tmp_path, monkeypatch):
    workdir = str(tmp_path)
    for key in ("ENABLED", "ATTRIBUTION_ENABLED", "TOPICS_ENABLED", "EPISODES_ENABLED", "KNOWLEDGE_LINKS_ENABLED"):
        monkeypatch.setenv("TCODE_RESEARCH_" + key, "1")
    monkeypatch.setenv("TCODE_RESEARCH_STORE_ROOT", str(tmp_path / ".store"))
    monkeypatch.setenv("TCODE_EVIDENCE_BACKGROUND_INDEX", "0")
    monkeypatch.setenv("TCODE_EVIDENCE_SEMANTIC_SEARCH", "0")
    owner = dict(tenant_id="t", user_id="u", workspace_id="w")
    context = SimpleNamespace(**owner)
    monkeypatch.setattr(research_api, "_workspace_context", lambda _: context)
    monkeypatch.setattr(research_api, "_workspace_path", lambda _: workdir)
    opts = dict(**owner, workdir=workdir)
    project, _ = ResearchTopicStore.ensure_project(title="Calibration", **opts)
    rid = project.research_id
    with closing(ResearchEventStore._connect(workdir)) as db:
        db.execute(
            "INSERT INTO research_findings(finding_id,schema_version,tenant_id,user_id,workspace_id,research_id,"
            "statement,provenance,evidence_ids_json,created_by,created_at,updated_at,idempotency_key) "
            """VALUES ('f1',1,?,?,?,?,'读数下降。校准是唯一原因。','user_stated','["e1"]','u','','','key')""",
            (*owner.values(), rid))

    def save(text="更换了探头", locator="第 2 页", eid="e1"):
        item = build_evidence_record(evidence_id=eid, content=text, title="交接记录", locator=locator,
                                     workdir=workdir, defer_embedding=True)
        EvidenceStore.save([item], workdir=workdir)

    save()
    app = FastAPI()
    app.include_router(research_api.router)
    path = "/api/research/projects/" + rid
    with TestClient(app) as client:
        def load():
            return client.get(path + "/finding-reviews")

        def source(key="evidence:e1"):
            return client.get(path + "/finding-reviews/source", params={"key": key})

        def record(item, **kwargs):
            body = dict(finding_revision=1, statement_excerpt="校准是唯一原因。", source_key=item["key"],
                        source_version=item["version"], decision="revise", relation="contradicts", reason="可能与探头有关")
            return client.post(path + "/findings/f1/reviews", json={**body, **kwargs})
        def transfer(**params):
            return client.post(path + "/batch-excerpt", json=params)

        yield SimpleNamespace(load=load, source=source, record=record, save=save, opts=opts, context=context,
                              rid=rid, transfer=transfer)


def test_review_upgrade_preserves_existing_findings_and_history(review):
    with closing(ResearchEventStore._connect(review.opts["workdir"])) as db:
        # Simulate the previous schema in the fixture's disposable database.
        statement = db.execute("SELECT * FROM research_findings WHERE finding_id='f1'").fetchone()
        db.execute("DROP TABLE research_finding_reviews")
        db.execute("UPDATE research_schema_meta SET value='26' WHERE key='schema_version'")
        initialize_schema(db)
        version = db.execute("SELECT value FROM research_schema_meta WHERE key='schema_version'").fetchone()[0]
        assert int(version) == SCHEMA_VERSION
        assert db.execute("SELECT * FROM research_findings WHERE finding_id='f1'").fetchone() == statement

    result = review.record(review.source().json())
    assert result.status_code == 200
    with closing(ResearchEventStore._connect(review.opts["workdir"])) as db:
        initialize_schema(db)
        assert db.execute("SELECT * FROM research_findings WHERE finding_id='f1'").fetchone() == statement
    assert [r["review_id"] for r in review.load().json()["reviews"]] == [result.json()["review_id"]]


def test_exact_review_is_append_only_and_requires_current_source(review):
    original = review.source().json()
    assert original["content"] == "更换了探头"
    assert not review.load().json()["read_only"]
    assert review.record(original, statement_excerpt="未写入原结论").status_code == 409
    assert review.record(original, finding_revision=9).status_code == 409
    assert review.record(original, reason=" ").status_code == 422
    first = review.record(original)
    assert first.status_code == 200, first.text
    prior = first.json()["review_id"]
    assert review.record(original).status_code == 409
    review.save(locator="第 3 页")
    moved = review.source().json()
    assert moved["version"] != original["version"]
    review.save("更换了探头，但发生在完成校准后。")
    updated = review.source().json()
    assert updated["version"] != moved["version"]
    assert review.record(original, expected_review_id=prior).status_code == 409
    assert review.record(updated, expected_review_id=prior, decision="defer", relation="context_only",
                         reason="访谈补全了时间顺序，仍需排查其他原因。").status_code == 200
    latest, previous = review.load().json()["reviews"]
    assert latest["decision"] == "defer" and previous["decision"] == "revise"
    assert previous["statement_excerpt"] == "校准是唯一原因。"
    assert previous["source_locator"] == "第 2 页"
    assert previous["source_version"] == original["version"]
    with closing(ResearchEventStore._connect(review.opts["workdir"])) as db:
        assert tuple(db.execute("SELECT current_revision, statement FROM research_findings").fetchone()) == (
            1, "读数下降。校准是唯一原因。")


def test_review_rejects_other_projects_owners_and_archived_writes(review, monkeypatch):
    source = review.source().json()
    review.save(eid="other")
    assert review.source("evidence:other").status_code == 404
    assert review.record(source, source_key="evidence:other").status_code == 404
    review.context.user_id = "foreign"
    assert review.load().status_code == 404
    assert review.record(source).status_code == 404
    review.context.user_id = "u"
    with monkeypatch.context() as disabled:
        disabled.setenv("TCODE_RESEARCH_KNOWLEDGE_LINKS_ENABLED", "0")
        assert review.load().json()["read_only"]
        assert review.record(source).status_code == 409
    ResearchTopicStore.set_project_status(review.rid, status="archived", **review.opts)
    assert review.load().json()["read_only"]
    assert review.record(source).status_code == 409


def test_missing_original_flags_existing_review_and_prevents_saving(review, tmp_path):
    path = tmp_path / "log.txt"
    path.write_text("更换探头")
    item = build_evidence_record(evidence_id="e1", content="更换探头", source_path="log.txt",
                                 workdir=str(tmp_path), defer_embedding=True)
    EvidenceStore.save([item], workdir=str(tmp_path))
    source = review.source().json()
    saved = review.record(source)
    assert saved.status_code == 200, saved.text
    path.unlink()
    data = review.load().json()
    assert data["sources"][0]["status"] == "missing"
    assert "缺失" in data["sources"][0]["notice"]
    assert review.record(source, expected_review_id=saved.json()["review_id"]).status_code == 409
    assert len(data["reviews"]) == 1


def test_transfer_only_selects_an_owned_current_snapshot(review, monkeypatch):
    owner = vars(review.context)
    sessions = {
        "origin": Session("origin", **owner, metadata={"mode": "research", "research_id": review.rid}),
        "target": Session("target", **owner),
    }

    async def get(sid, **scope):
        assert scope == owner
        return sessions.get(sid)

    monkeypatch.setattr(research_api.SessionManager, "get", get)
    monkeypatch.setattr(research_api.ServerState, "is_running", lambda _: False)
    store = ResearchExperimentStore
    hypothesis = store.create_hypothesis(research_id=review.rid, statement="漂移降低", **review.opts)
    store.set_hypothesis_status(hypothesis.hypothesis_id, "approved", **review.opts)
    experiment = store.create_experiment(research_id=review.rid, hypothesis_id=hypothesis.hypothesis_id,
                                         title="测量", **review.opts)
    a = dict(id="a", label="基线", kind="measurement", conditions="25 °C", values=[1, 2], mean=1.5)
    b = dict(id="b", label="计算", kind="prediction", baseline_id="a", values=[9], mean=9)

    def save(version, batches):
        store.save_goal_record(experiment.experiment_id, research_id=review.rid, **review.opts, record={
            "session_id": "origin", "goal_id": "goal", "revision": version, "id": str(version),
            "batches": batches, "note": "不带到目标会话"})

    save(1, [a, b])
    args = dict(source_session_id="origin", batch_id="b", record_id="1", experiment_id=experiment.experiment_id)
    preview = review.transfer(**args)
    assert preview.status_code == 200, preview.text
    data = preview.json()
    assert "预测" in data["title"] and "均值 9" in data["text"]
    assert "不带到目标会话" not in preview.text and "25 °C" not in preview.text
    assert review.transfer(**args, target_session_id="target").status_code == 422
    args.update(target_session_id="target", sha256=data["sha256"])
    assert review.transfer(**args).json() == data
    for key, val, status in [
        ("target_session_id", "origin", 422), ("target_session_id", "unknown", 404),
        ("record_id", "missing", 404), ("experiment_id", "other", 404),
        ("sha256", "b" * 64, 409), ("batch_id", "a", 409),
    ]:
        assert review.transfer(**{**args, key: val}).status_code == status
    sessions["target"].metadata = {"research_id": "other"}
    assert review.transfer(**args).status_code == 409
    sessions["target"].metadata = {}
    save(2, [a, b])
    assert review.transfer(**args).json() == data
    save(3, [a, b, dict(a, id="c", supersedes_id="a", correction_reason="温度录错")])
    assert review.transfer(**args).status_code == 409
    sessions["origin"].metadata = {}
    assert review.transfer(**{**args, "record_id": "3", "batch_id": "c"}).status_code == 409


def test_registered_batch_correction_keeps_identity_and_marks_dependent_comparison(review):
    store = ResearchExperimentStore
    hypothesis = store.create_hypothesis(research_id=review.rid, statement="漂移降低", **review.opts)
    store.set_hypothesis_status(hypothesis.hypothesis_id, "approved", **review.opts)
    experiment = store.create_experiment(research_id=review.rid, hypothesis_id=hypothesis.hypothesis_id,
                                         title="测量", **review.opts)

    def save(version, batches):
        store.save_goal_record(experiment.experiment_id, research_id=review.rid, **review.opts, record={
            "session_id": "s", "goal_id": "goal", "revision": version, "id": str(version), "batches": batches})

    a = dict(id="a", label="基线", kind="measurement", conditions="25 °C", values=[1, 2], mean=1.5)
    b = dict(id="b", label="比较", kind="prediction", baseline_id="a", values=[1])
    save(1, [a, b])
    original, comparison = [item for item in review.load().json()["sources"] if item["kind"] == "batch"]
    assert "实测" in original["title"] and "预测" in comparison["title"]
    assert review.record(original).status_code == 200
    save(2, [a, b])
    assert review.source(original["key"]).json()["version"] == original["version"]
    save(4, [a, b, dict(a, id="c", label="新基线", conditions="35 °C", supersedes_id="a", correction_reason="温度录入有误")])
    # An older export can finish saving after the correction.
    save(3, [a, b])
    changed = review.source(original["key"]).json()
    assert "35 °C" in changed["locator"] and "温度录入有误" in changed["content"]
    assert changed["version"] != original["version"]
    assert review.record(original).status_code == 409
    dependent = review.source(comparison["key"]).json()
    assert dependent["status"] == "stale" and "基线" in dependent["notice"]
    assert review.record(dependent).status_code == 409
    assert review.load().json()["reviews"][0]["source_locator"].endswith("25 °C")


def test_reviews_follow_workspace_deletion(review):
    assert review.record(review.source().json()).status_code == 200
    ResearchEventStore.delete_workspace_data(**review.opts)
    with closing(ResearchEventStore._connect(review.opts["workdir"])) as db:
        assert db.execute("SELECT COUNT(*) FROM research_finding_reviews").fetchone()[0] == 0
