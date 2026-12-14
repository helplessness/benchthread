from tcode_agent.server.paper_wiki_loader import paper_wiki_module


def _seed_topic_evidence(workdir, documents):
    # Approval now checks the live records against the snapshot taken at staging.
    from tcode_agent.evidence.store import EvidenceStore, build_evidence_record

    for evidence_id, doc_id in documents.items():
        EvidenceStore.add(build_evidence_record(
            evidence_id=evidence_id, content=f"调查记录：{doc_id}", kind="paper_chunk",
            source_type="paper", metadata={"paper_doc_id": doc_id}, defer_embedding=True,
        ), workdir=str(workdir))


def test_reopened_topic_page_retains_only_approved_claim_and_both_sources(tmp_path):
    store_type = paper_wiki_module().PaperWikiStore
    def reopen():
        return store_type(library_root=tmp_path / "library", workdir=str(tmp_path))
    store = reopen()
    _seed_topic_evidence(tmp_path, {"morning-table": "morning", "evening-table": "evening", "third-note": "notes"})
    claims = [
        {"statement": "两份调查的观察时段不同，不能直接比较客流量。",
         "scope":{"source_doc_ids":["morning","evening"]},
         "evidence_ids": ["morning-table", "evening-table"]},
        {"statement": "尚未审核的解释。", "evidence_ids": ["third-note"]},
    ]
    proposal = store.stage_proposal(
        operations=[{"type": "upsert_page", "page": {
            "title": "展馆客流调查", "canonical_key": "topic:attendance",
            "claims": claims, "source_doc_ids": ["morning", "evening", "notes"],
        }}], trigger_kind="topic_synthesis", trigger_doc_ids=["morning", "evening", "notes"],
        created_by="fixture",
    )
    from importlib import import_module
    review = import_module(f"{paper_wiki_module().__name__}.review")
    selection = review.default_review_selection(review.build_review_model(proposal["operations"]))
    selection["operations"][0]["accepted_claim_change_ids"].pop()
    applied = store.approve_and_apply_proposal(proposal["proposal_id"], actor="reviewer",
                                              expected_hash=proposal["proposal_hash"], selection=selection)
    page = reopen().get_page(applied["applied_page_ids"][0])
    assert [c["statement"] for c in page["claims"]] == [claims[0]["statement"]]
    assert set(page["claims"][0]["evidence_ids"]) == set(claims[0]["evidence_ids"])
    assert "third-note" not in page["evidence_ids"]
    assert page["source_doc_ids"] == ["morning","evening"]


def test_topic_sources_exclude_foreign_and_outdated_records():
    from importlib import import_module
    from types import SimpleNamespace
    collect = import_module(f"{paper_wiki_module().__name__}.topic").collect_topic_sources
    def page(doc):
        return dict(page_type="paper", status="canonical", canonical_key=f"paper:{doc}",
                    title=doc, source_doc_ids=[doc], revision=2, evidence_ids=["one", "two", "three"])
    def evidence(ids):
        return [dict(evidence_id=eid, locator="p. 2", content="Sample passage", source_type="paper",
                     artifact_refs={"doc_id": owner}, status=status)
                for eid, owner, status in [("one", "A", "active"), ("two", "B", "active"),
                                            ("three", "A", "superseded")]]
    sources = collect(SimpleNamespace(get_page=page, evidence_records=evidence), ["A", "B"])
    assert [[e["evidence_id"] for e in s["evidence"]] for s in sources] == [["one"], ["two"]]
    assert [s["omitted_count"] for s in sources] == [2, 2]


def test_topic_judgment_requires_evidence_from_distinct_selected_papers():
    from importlib import import_module
    import pytest
    topic = import_module(f"{paper_wiki_module().__name__}.topic")
    sources = [{"doc_id": doc, "evidence": [{"evidence_id": eid} for eid in ids]}
               for doc, ids in [("one", ["e1", "e2"]), ("two", ["e3"])]]
    def build(ids):
        payload = topic.Synthesis(findings=[topic.Finding(kind="条件不可比",
                                  statement="两次观察的时段不同", evidence_ids=ids)])
        return topic.topic_operation("museum", "展厅客流", sources, payload)["page"]
    for ids in [["e1", "foreign"], ["e1", "e2"]]:
        with pytest.raises(topic.WikiValidationError):
            build(ids)
    page = build(["e1", "e3"])
    assert page["canonical_key"] == "research-topic:museum"
    assert page["claims"][0]["scope"]["source_doc_ids"] == ["one", "two"]
    assert "content" not in page and "summary" not in page


def test_topic_job_repeat_returns_same_proposal_and_never_publishes(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from uuid import uuid4
    from tcode_agent.server import research_api as api

    wiki = paper_wiki_module()
    store = wiki.PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    project = SimpleNamespace(title="展厅", status="active")
    monkeypatch.setattr(api, "_topic_wiki_scope", lambda *_: (project, store,
                                                              SimpleNamespace(user_id="reviewer")))
    monkeypatch.setattr(wiki, "collect_topic_sources", lambda *_: [])
    calls = []
    async def generate(*args, **kwargs):
        calls.append(kwargs["research_id"])
        store.stage_proposal(operations=[{"type":"upsert_page","page":{
            "title":"展厅","canonical_key":"research-topic:museum",
            "claims":[{"statement":"测试结论","evidence_ids":["e1"]}]}}],
            trigger_kind="topic_synthesis", trigger_doc_ids=["A","B"], created_by="tester", topic_job_id=kwargs["job_id"])
        raise OSError("模拟提案事务提交后、后台执行器返回前失败")
    monkeypatch.setattr(wiki, "synthesize_topic", generate)
    async def verify():
        body = api.TopicWikiBuildRequest(page_ids=["page-A", "page-B"], request_id=uuid4())
        a, b = await asyncio.gather(*(api.build_topic_wiki("museum", body, None) for _ in range(2)))
        assert a["job_id"] == b["job_id"]
        restored = await api.latest_topic_wiki_job("museum", None)
        assert restored["job"]["job_id"] == a["job_id"]
        await asyncio.gather(*api._topic_wiki_tasks)
        replay = await api.build_topic_wiki("museum", body, None)
        reopened = wiki.PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
        persisted = reopened.latest_topic_job("museum")
        assert replay == persisted and replay["status"] == "completed"
        proposal = reopened.get_proposal(replay["result"]["proposal_id"])
        assert [p["proposal_id"] for p in reopened.list_proposals()["proposals"]] == [proposal["proposal_id"]]
        assert calls == ["museum"] and store.published_topic_page_id("museum") is None
        orphan = store.create_job(job_type="topic_synthesis", payload={"research_id":"museum"})
        recovered = (await api.latest_topic_wiki_job("museum", None))["job"]
        assert recovered["job_id"] == orphan["job_id"] and recovered["status"] == "failed"
        assert "中断" in recovered["message"] and calls == ["museum"]
        import pytest
        from fastapi import HTTPException
        project.status = "archived"
        with pytest.raises(HTTPException) as error:
            await api.build_topic_wiki("museum", body, None)
        assert error.value.status_code == 409
        assert (await api.published_topic_wiki("museum", None))["page_id"] is None
    asyncio.run(verify())


def test_live_topic_job_is_not_interrupted_by_another_process(tmp_path):
    import subprocess
    import sys
    from tcode_agent.server import research_api as api

    store = paper_wiki_module().PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    process = subprocess.Popen([sys.executable, "-c", """
import sys
from pathlib import Path
from types import SimpleNamespace
from tcode_agent.server.research_api import _try_topic_lock
lease = _try_topic_lock(SimpleNamespace(state_root=Path(sys.argv[1])), "test-topic")
assert lease
print("ready", flush=True)
sys.stdin.readline()
""", str(store.state_root)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert process.stdout.readline().strip() == "ready"
        job = store.create_job(job_type="topic_synthesis", payload={"research_id":"test-topic"})
        lease = api._try_topic_lock(store, "test-topic")
        assert lease is None
        assert api._topic_job_state(store, "test-topic", lease)["status"] == "queued"
    finally:
        process.kill()
        process.communicate(timeout=10)
    with api._try_topic_lock(store, "test-topic") as lease:
        recovered = api._topic_job_state(store, "test-topic", lease)
        assert recovered["job_id"] == job["job_id"] and recovered["status"] == "failed"


def test_topic_lookup_and_body_follow_reviewed_revision_not_title(tmp_path):
    import pytest
    wiki = paper_wiki_module()
    store = wiki.PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    _seed_topic_evidence(tmp_path, {"ev-1": "one", "ev-2": "two"})
    def draft(topic, statement):
        return store.stage_proposal(operations=[{"type": "upsert_page", "page": {
            "title": "同名调查", "status": "canonical", "canonical_key": "research-topic:" + topic,
            "claims": [{"statement": statement, "evidence_ids": ["ev-1", "ev-2"]}],
        }}], trigger_kind="topic_synthesis", trigger_doc_ids=["one", "two"], created_by="tester")
    def approve(d):
        return store.approve_and_apply_proposal(d["proposal_id"], actor="tester",
                                                expected_hash=d["proposal_hash"])
    a = draft("A", "旧的判断")
    competing = draft("A", "从未批准")
    approve(a)
    with pytest.raises(wiki.WikiConflictError):
        approve(competing)
    approve(draft("B", "另一个课题"))
    approve(draft("A", "最新审核结论"))
    a_id, b_id = (store.published_topic_page_id(k) for k in ("A", "B"))
    assert a_id != b_id
    assert store.get_page(a_id)["content"] == "## 综合结论\n\n- 最新审核结论"
    assert store.get_page(b_id)["content"] == "## 综合结论\n\n- 另一个课题"
