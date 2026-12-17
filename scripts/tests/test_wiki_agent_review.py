import asyncio

import pytest
from fastapi import HTTPException

from plugins.paper_research_workflow.wiki import PaperWikiStore, WikiConflictError
from tcode_agent.evidence.store import EvidenceStore, build_evidence_record
from tcode_agent.server import wiki_review as review


@pytest.fixture
def sample(tmp_path, monkeypatch):
    store = PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    text = "Example method was used in this paper."
    EvidenceStore.add(build_evidence_record(evidence_id="paper-one", content=text,
                      defer_embedding=True), workdir=str(tmp_path))
    ops = []
    for i, (name, scope) in enumerate([("Example method", {}), ("Second", {"attribution_pending": True}),
                                       ("Third", {"metrics": [{"value": 3}]})]):
        ops.append({"type": "upsert_page", "page": {"title": name, "page_type": "method",
            "canonical_key": "method:" + str(i), "content": "unreviewed text",
            "claims": [{"statement": text, "origin": "configured_entity_extraction",
                       "scope": {"entity_type": "method", **scope}, "evidence_ids": ["paper-one"]}]}})
    p = store.stage_proposal(operations=ops, trigger_kind="paper_ingest", trigger_doc_ids=["doc"],
                             created_by="owner")
    async def optimistic(store, batch):
        return [{"id": r["id"], "risk": "low", "reason": "supported"} for r in batch], {"model":"mock", "tokens":42}
    monkeypatch.setattr(review, "judge", optimistic)
    return store, p


def test_alias_overlap_checks_page_type_without_auto_approving(sample):
    store, p = sample
    page = p["operations"][2]["page"]
    page["aliases"] = ["EXAMPLE method"]
    change = p["review_model"]["operations"][0]["claim_changes"][0]["change_id"]
    assert not review.inputs(store, p)[change][1]
    assert {issue["key"] for issue in store.review_identities(p)} == {"method:0", "method:2"}
    page["page_type"] = "protein"
    assert not store.review_identities(p)
    _, reason, literal = review.inputs(store, p)[change]
    assert not reason and not literal
    page["aliases"] = ["unrelated"]
    assert review.inputs(store, p)[change][2]


def test_auto_review_with_scope_and_reauthorization(sample):
    store, p = sample
    pid = p["proposal_id"]
    job = store.create_job(job_type="wiki_review")
    result = asyncio.run(review.run(store, p, job["job_id"], "owner"))
    assert sorted(v["risk"] for v in result["items"].values()) == ["high", "low", "medium"]
    assert review.apply_low(store, p, result, review.DEFAULT_POLICY, "owner") == {}
    body = {"hash": p["proposal_hash"], "policy": {"mode": "auto", "types": ["method"]}}
    with pytest.raises(HTTPException):
        review.save(store, pid, "owner", body)
    review.save(store, pid, "owner", {**body, "authorize": True})
    policy = review.read(store, review.POLICY)
    review.save(store, pid, "owner", {**body, "policy": {"mode": "manual"}})
    with pytest.raises(WikiConflictError):
        review.apply_low(store, p, result, policy, "owner")
    review.save(store, pid, "owner", {**body, "authorize": True})
    applied = review.apply_low(store, p, result, review.read(store, review.POLICY), "owner")
    page, = applied["applied_page_ids"]
    assert "unreviewed text" not in store.get_page(page)["content"]
    assert len(store.get_proposal(applied["remaining_proposal_id"])["operations"]) == 2
    undo = lambda shared: store.undo_review_batch(pid, actor="owner", expected_approval=applied["approval_hash"], shared=shared)
    with pytest.raises(WikiConflictError):
        undo(lambda _: True)
    undo(lambda _: False)
    assert store.get_page(page)["status"] == "archived"
    with pytest.raises(WikiConflictError):
        undo(lambda _: False)


def test_revision_preserves_source_and_stale_parent(sample):
    store, p = sample
    op = p["review_model"]["operations"][0]
    change = op["claim_changes"][0]
    args = dict(actor="owner", expected_hash=p["proposal_hash"], change_id=change["change_id"],
                statement="Corrected statement.")
    child = store.get_proposal(store.revise_review_claim(p["proposal_id"], **args)["proposal_id"])
    assert child["operations"][0]["page"]["claims"][0]["evidence_ids"] == ["paper-one"]
    assert child["operations"][0]["page"]["claims"][0]["statement"] == args["statement"]
    assert store.get_proposal(p["proposal_id"])["status"] == "superseded"
    with pytest.raises(WikiConflictError):
        store.revise_review_claim(p["proposal_id"], **args)


def test_batch_undo_protects_newer_versions(sample):
    store, p = sample
    selected = [{"operation_index": op["operation_index"], "include_operation": True,
                 "accepted_claim_change_ids": [c["change_id"] for c in op["claim_changes"]]}
                for op in p["review_model"]["operations"]]
    result = store.approve_and_apply_proposal(p["proposal_id"], actor="owner", expected_hash=p["proposal_hash"],
                                              selection={"operations": selected})
    first, _, last = result["applied_page_ids"]
    store.save_page({**store.get_page(last), "title": "Edited"}, actor="owner")
    with pytest.raises(WikiConflictError):
        store.undo_review_batch(p["proposal_id"], actor="owner", expected_approval=result["approval_hash"], shared=lambda _: False)
    assert store.get_page(first)["status"] != "archived"


def test_review_evidence_cache_and_draft(sample, monkeypatch):
    store, p = sample
    pid = p["proposal_id"]
    review.save(store, pid, "owner", {"hash": p["proposal_hash"], "draft": {"comment": "later"}})
    assert review.state(store, pid, "owner")["draft"]["comment"] == "later"
    assert not review.state(store, pid, "other")["draft"]
    with pytest.raises(HTTPException):
        review.save(store, pid, "owner", {"hash": "obsolete", "draft": {}})
    jid = store.create_job(job_type="wiki_review")["job_id"]
    asyncio.run(review.run(store, p, jid, "owner"))
    assert asyncio.run(review.run(store, p, jid, "owner"))["cached"] == 2
    monkeypatch.setattr(EvidenceStore, "get_many", lambda *a, **kw: {})
    current = asyncio.run(review.run(store, p, jid, "owner"))
    assert all(r["risk"] == "high" for r in current["items"].values())


def test_review_one_and_continue(sample):
    store, p = sample
    jid = store.create_job(job_type="wiki_review")["job_id"]
    first = asyncio.run(review.run(store,p,jid,"owner",operation_index=0))
    assert first["tokens"] == 42 and first["calls"] == 1
    assert len(first["items"]) == 2  # one model vote, one deterministic warning
    continued = asyncio.run(review.run(store,p,jid,"owner"))
    assert continued["cached"] == 1 and len(continued["items"]) == 3


def test_scoped_review_reports_only_current_entry_and_keeps_other_verdicts(sample, monkeypatch):
    store, p = sample
    jid = store.create_job(job_type="wiki_review")["job_id"]
    asyncio.run(review.run(store, p, jid, "owner"))
    snapshots = []

    async def timeout(store, batch):
        snapshots.append(store.get_job(jid)["result"]["live"])
        raise TimeoutError

    monkeypatch.setattr(review, "judge", timeout)
    result = asyncio.run(review.run(store, p, jid, "owner", force=True, operation_index=0))
    assert [s["retry"] for s in snapshots] == [False, True]
    assert all((s["total"], s["remaining"], s["reviewed"]) == (1, 1, 0) for s in snapshots)
    assert result["cached"] == 1 and len(result["items"]) == 3
    assert sum(v["risk"] == "unknown" for v in result["items"].values()) == 1


def test_invalid_batch_does_not_count_as_reviewed(sample, monkeypatch):
    store, p = sample
    pid = p["proposal_id"]
    attempts = []
    monkeypatch.setattr(review, "REVIEW_BATCH", 1)

    async def judge(store, batch):
        jid = review.TASKS[(str(store.root), pid)][0]
        attempts.append(store.get_job(jid)["result"]["live"])
        answer = [] if len(attempts) < 3 else [{"id":batch[0]["id"], "risk":"medium", "reason":"check"}]
        return answer, {"model":"mock", "tokens":1}

    monkeypatch.setattr(review, "judge", judge)

    async def exercise():
        job = await review.start(store, pid, "owner", {"hash":p["proposal_hash"]})
        await review.TASKS[(str(store.root), pid)][1]
        done = store.get_job(job["job_id"])
        assert done["result"]["partial"] and done["result"]["remaining"] == 1
        assert done["result"]["missing"] == 1 and done["progress"] == pytest.approx(2/3)
        assert [s["missing"] for s in attempts] == [0, 0, 1]
        assert all((s["reviewed"],s["remaining"]) == (1, 2) for s in attempts)
        assert not done["result"].get("approved")

    asyncio.run(exercise())


def test_large_queue_retains_live_reviews_without_expanding_history(sample):
    store, _ = sample
    old = store.create_job(job_type="wiki_review")
    store.update_job(old["job_id"], status="completed", progress=1)
    live = store.create_job(job_type="wiki_review")
    store.update_job(live["job_id"], status="running", progress=.5)
    for _ in range(35):
        store.create_job(job_type="wiki_review")
    assert store.list_jobs()["count"] == 30
    active = store.list_jobs(include_active_reviews=True)["jobs"]
    assert len(active) == 36 and active[-1]["job_id"] == live["job_id"]
    assert old["job_id"] not in {row["job_id"] for row in active}
    assert store.list_jobs(status="queued", limit=5, include_active_reviews=True)["count"] == 5


def test_cancel_before_worker_starts(sample):
    store, p = sample
    async def exercise():
        job = await review.start(store,p["proposal_id"],"owner",{"hash":p["proposal_hash"]})
        review.cancel(store,p["proposal_id"])
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert store.get_job(job["job_id"])["status"] == "failed"
        assert (str(store.root),p["proposal_id"]) not in review.TASKS
    asyncio.run(exercise())


def test_proposal_tool_bounded_detail(sample):
    from plugins.paper_research_workflow.plugin import _proposal_slice, PaperWikiProposalParameters
    _, p = sample
    p["applied_operations"] = ["x"*3000000]
    summary = _proposal_slice(p, PaperWikiProposalParameters(limit=1))
    assert summary["claim_count"] == 3 and summary["next_offset"] == 1
    assert len(summary["pages"]) == 1 and "applied_operations" not in summary
    assert len(_proposal_slice(p, PaperWikiProposalParameters(operation_index=1))["claims"]) == 1


def test_dead_process_does_not_leave_review_running(sample,monkeypatch):
    store, _ = sample
    job = review.create_owned_job(store,"wiki_review",{},"queued")
    assert review.reconcile(store,job)["status"] == "queued"
    def missing(pid, sig):
        raise ProcessLookupError
    job["payload"]["owner_pid"] += 1
    monkeypatch.setattr(review.os,"kill",missing)
    assert review.reconcile(store,job)["status"] == "failed"
    old = store.create_job(job_type="wiki_review")
    assert review.reconcile(store,old)["status"] == "queued"


def test_long_passage_and_duplicate_votes(sample, monkeypatch):
    store, p = sample
    change = p["review_model"]["operations"][0]["claim_changes"][0]
    change["after"]["scope"]["source_quote"] = change["after"]["statement"]
    rec = build_evidence_record(evidence_id="paper-one", content="a"*3000+change["after"]["statement"],
                                defer_embedding=True)
    p["validation"]["evidence_snapshot"]["paper-one"] = rec.source_version
    monkeypatch.setattr(EvidenceStore,"get_many",lambda *a,**k:{"paper-one":rec})
    assert not review.inputs(store,p)[change["change_id"]][1]
    async def repeated(store,batch):
        return [{"id":batch[0]["id"],"risk":"low","reason":"ok"}]*2,{"model":"fake","tokens":10}
    monkeypatch.setattr(review,"judge",repeated)
    jid = store.create_job(job_type="wiki_review")["job_id"]
    result = asyncio.run(review.run(store,p,jid,"owner",operation_index=0))
    assert result["items"][change["change_id"]]["risk"]=="unknown"
