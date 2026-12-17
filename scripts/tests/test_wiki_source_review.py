"""Repeated extracts and resolution are review operations, never implicit publication."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy

import pytest
from fastapi import HTTPException

from plugins.paper_research_workflow.wiki import PaperWikiStore, WikiConflictError, WikiValidationError
from plugins.paper_research_workflow.wiki import external_sources as external
from plugins.paper_research_workflow.wiki.review import default_review_selection
from scripts.tests.wiki_materials_fixture import DOC, TABLE, seed_materials
from tcode_agent.evidence.store import EvidenceStore, build_evidence_record
from tcode_agent.server import wiki_review as review, wiki_review_process as process


@pytest.fixture
def wiki(tmp_path):
    return PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path), vector_search_enabled=False)


def from_file(wiki, page, file, quote, *, line=1, statement=None, claim=""):
    root = str(wiki.workdir)
    meta = external.normalize_file_source({"path": str(file), "quote": quote, "locator": f"L{line}"},
                                          workdir=root, actor="owner")
    record = external.file_evidence(meta, statement or quote, workdir=root, actor="owner")
    EvidenceStore.upsert_many([record], workdir=root)
    return wiki.stage_conversation_claim(
        page_id=page["page_id"], revision=page["revision"], claim_id=claim, statement=statement or quote,
        evidence_ids=[record.evidence_id], actor="owner", source_kind="file", source_meta=meta,
    )


def publish(wiki, p, selection=None):
    return wiki.approve_and_apply_proposal(
        p["proposal_id"], actor="owner", expected_hash=p["proposal_hash"],
        selection=selection or default_review_selection(p["review_model"]),
    )


@pytest.mark.parametrize("suffix", ["txt", "md", "csv", "tsv"])
def test_single_source_file_deltas_are_selectable_not_merged_by_title(wiki, tmp_path, suffix):
    page = wiki.save_page({"title": "Catalog", "page_type": "method", "content": "Keep notes"}, actor="owner")
    f = tmp_path / ("notes." + suffix)
    f.write_text("First entry\nSecond entry\n")
    other = tmp_path / "other" / f.name
    other.parent.mkdir()
    other.write_bytes(f.read_bytes())
    a = from_file(wiki, page, f, "First entry")
    b = from_file(wiki, page, f, "Second entry", line=2)
    assert b["source_review"]["batch_count"] == 2 and b["review_model"]["change_count"] == 2
    assert wiki.get_proposal(a["proposal_id"])["current_proposal_id"] == b["proposal_id"]
    again = from_file(wiki, page, f, "First entry")
    assert again["proposal_id"] == b["proposal_id"] and again["review_model"] == b["review_model"]
    assert from_file(wiki, page, other, "First entry")["source_review"]["batch_count"] == 1
    assert not wiki.get_page(page["page_id"])["claims"]
    with pytest.raises(WikiConflictError):
        publish(wiki, a)
    selection = default_review_selection(b["review_model"])
    selection["operations"][0]["accepted_claim_change_ids"].pop()
    result = publish(wiki, b, selection)
    child = wiki.get_proposal(result["remaining_proposal_id"])
    assert child["source_review"]["batch_count"] == 2 and child["review_model"]["change_count"] == 1
    assert len(wiki.get_page(page["page_id"])["claims"]) == 1
    publish(wiki, child)
    saved = wiki.get_page(page["page_id"])
    assert saved["content"] == "Keep notes"
    assert {c["statement"] for c in saved["claims"]} == {"First entry", "Second entry"}


@pytest.mark.parametrize("keep_old", [True, False])
def test_same_file_changed_line_requires_choice_and_preserves_raw_snapshot(tmp_path, wiki, keep_old):
    f = tmp_path / "notes.md"
    page = wiki.save_page({"title": "Catalog", "page_type": "method"}, actor="owner")
    f.write_text("Blue catalog\n")
    old = from_file(wiki, page, f, "Blue catalog")
    f.write_text("Orange catalog\n")
    p = from_file(wiki, page, f, "Orange catalog")
    diff, = p["source_review"]["conflicts"]
    with pytest.raises(WikiConflictError, match="分歧"):
        publish(wiki, p)
    choose = "current" if keep_old else diff["alternatives"][0]["id"]
    resolve = lambda option: wiki.resolve_review_conflicts(
        p["proposal_id"], actor="owner", expected_hash=p["proposal_hash"], choices={diff["id"]: option})
    with pytest.raises(WikiValidationError):
        resolve("invalid")
    child = wiki.get_proposal(resolve(choose)["proposal_id"])
    assert not child["source_review"]["conflicts"]
    with pytest.raises(WikiConflictError):
        resolve(choose)
    assert wiki.get_proposal(old["proposal_id"])["operations"] == old["operations"]
    assert not wiki.get_page(page["page_id"])["claims"]
    publish(wiki, child)
    saved, = wiki.get_page(page["page_id"])["claims"]
    assert saved["statement"] == ("Blue catalog" if keep_old else "Orange catalog")
    assert saved["scope"]["external_source"]["quote"] == saved["statement"]


def doc_claim(wiki, text, cid, title="Catalog", key="catalog", doc="source", **scope):
    eid = "ref-" + doc + "-" + cid
    EvidenceStore.add(build_evidence_record(evidence_id=eid, content=title + ": " + text,
                      defer_embedding=True), workdir=str(wiki.workdir))
    return {"type": "upsert_page", "page": {"title": title, "page_type": "method",
            "canonical_key": "method:" + key, "source_doc_ids": [doc],
            "claims": [{"statement": text, "origin": "configured_entity_extraction", "claim_id": cid,
                        "scope": {"entity_type": "method", **scope}, "evidence_ids": [eid]}]}}


def stage(wiki, *ops, doc="source", mode="full", **kwargs):
    return wiki.stage_proposal(operations=list(ops), trigger_kind="paper_ingest", trigger_doc_ids=[doc],
                               created_by="owner", source_mode=mode, **kwargs)


def test_inflight_review_deltas_stop_and_resume(wiki, monkeypatch):
    p = stage(wiki, *(doc_claim(wiki, f"Section {i}.", str(i), f"Entry {i}", str(i)) for i in range(13)))
    pid = p["proposal_id"]
    request = {"hash": p["proposal_hash"]}
    entered = asyncio.Event()
    calls = []

    async def judge(store, batch):
        calls.append([row["id"] for row in batch])
        if len(calls) == 2:
            entered.set()
            await asyncio.Event().wait()
        return [{"id": row["id"], "risk": "low", "reason": "supported"} for row in batch], {"model":"mock", "tokens":1}

    monkeypatch.setattr(review, "judge", judge)

    async def exercise():
        job = await review.start(wiki, pid, "owner", request)
        key = (str(wiki.root), pid)
        task = review.TASKS[key][1]
        await asyncio.wait_for(entered.wait(), timeout=4)
        body = {**request, "job_id": job["job_id"]}
        snapshot = wiki.get_job(job["job_id"])
        assert snapshot["status"] == "running"
        live = snapshot["result"]["live"]
        assert (live["remaining"], live["reviewed"], live["cursor"], live["batch"]) == (3, 10, 10, 2)
        assert "supported" not in str(snapshot) and "items" not in snapshot["result"]
        delta = review.progress(wiki, pid, "owner", body)
        assert list(delta["items"]) == calls[0]
        assert set(next(iter(delta["items"].values()))) == {"risk", "reason", "source"}
        assert not review.progress(wiki, pid, "owner", {**body, "offset":10})["items"]
        for wrong in [{"job_id":"old"}, {"hash":"old"}, {"offset":-1}, {"offset":11}]:
            with pytest.raises(HTTPException):
                review.progress(wiki, pid, "owner", {**body, **wrong})
        with pytest.raises(HTTPException):
            review.progress(wiki, pid, "other", body)
        with pytest.raises(HTTPException):
            review.cancel(wiki, pid, "stale")
        review.cancel(wiki, pid, job["job_id"])
        with pytest.raises(asyncio.CancelledError):
            await task
        stopped = wiki.get_job(job["job_id"])
        assert stopped["result"]["stopped"] and stopped["progress"] == pytest.approx(10/13)
        assert len(review.state(wiki, pid, "owner")["review"]["items"]) == 10
        next_job = await review.start(wiki, pid, "owner", request)
        await review.TASKS[key][1]
        final = wiki.get_job(next_job["job_id"])
        assert final["result"]["cached"] == 10 and final["result"]["remaining"] == 0
        assert calls[1] == calls[2] and len(calls[2]) == 3
        assert wiki.get_proposal(pid)["status"] == "pending_review"

    asyncio.run(exercise())


def test_two_workers_retry_and_distinct_docs(wiki):
    rows = [doc_claim(wiki, text, str(i)) for i, text in enumerate(("First description.", "Another description."))]
    with ThreadPoolExecutor(max_workers=2) as pool:
        done = [pool.submit(stage, wiki, op, idempotency_key=str(i)) for i, op in enumerate(rows)]
        results = [task.result() for task in done]
    current = next(p for p in results if p["source_review"]["batch_count"] == 2)
    again = stage(wiki, rows[0], idempotency_key="0")
    assert current["proposal_id"] == again["proposal_id"] and current["review_model"]["change_count"] == 2
    distinct = stage(wiki, doc_claim(wiki, "Unrelated description.", "c", doc="other"), doc="other")
    assert distinct["source_review"]["batch_count"] == 1
    with closing(wiki._connect()) as db:
        assert db.execute("SELECT count(*) FROM proposals WHERE status='pending_review'").fetchone()[0] == 2


@pytest.mark.parametrize("low", [False, True])
def test_disagreement_only_holds_one_claim_not_the_entire_page(wiki, monkeypatch, low):
    current = doc_claim(wiki, "Disputed note.", "a")
    original = current["page"]
    original.update(content="Disputed note.", summary="Disputed note.")
    original["claims"] += doc_claim(wiki, "Other note.", "b")["page"]["claims"]
    stage(wiki, current)
    changed = deepcopy(current)
    changed["page"]["claims"] = [dict(original["claims"][0], statement="A different note.")]
    p = stage(wiki, changed)
    conflict, = p["source_review"]["conflicts"]
    with pytest.raises(WikiConflictError, match="分歧"):
        publish(wiki, p)
    if low:
        result = judged(wiki, p, monkeypatch)
        applied = review.approve_low(wiki, p["proposal_id"], "owner", {"hash": p["proposal_hash"], "job_id":result["job_id"]})
        assert applied["approved_count"] == 1
    else:
        pick = default_review_selection(p["review_model"])
        pick["operations"][0]["accepted_claim_change_ids"] = [
            c["change_id"] for c in p["review_model"]["operations"][0]["claim_changes"] if c["claim_key"] == "b"]
        applied = publish(wiki, p, pick)
    saved = wiki.get_page(applied["applied_page_ids"][0])
    assert [c["claim_id"] for c in saved["claims"]] == ["b"]
    assert "Disputed note" not in saved["content"] + saved["summary"]
    assert saved["evidence_ids"] == ["ref-source-b"]
    remainder = wiki.get_proposal(applied["remaining_proposal_id"])
    assert remainder["review_model"]["change_count"] == 1
    assert remainder["source_review"]["conflicts"] == [conflict]
    child = wiki.resolve_review_conflicts(remainder["proposal_id"], expected_hash=remainder["proposal_hash"],
                                          actor="owner", choices={conflict["id"]: "current"})
    publish(wiki, wiki.get_proposal(child["proposal_id"]))
    assert {c["claim_id"] for c in wiki.get_page(saved["page_id"])["claims"]} == {"a", "b"}


def resolve_identity(wiki, p, issue, choice):
    result = wiki.resolve_review_identity(
        p["proposal_id"], actor="owner", expected_hash=p["proposal_hash"], key=issue["key"],
        fingerprint=issue["fingerprint"], choice=choice)
    return wiki.get_proposal(result["proposal_id"])


@pytest.mark.parametrize("choice", ["merge", "independent"])
def test_duplicate_identity_is_one_decision_not_a_claim_defect(wiki, choice):
    a = doc_claim(wiki, "First description.", "a")
    b = doc_claim(wiki, "Second description.", "b", key="other", entity="Catalog")
    p = stage(wiki, a, b)
    issues = wiki.review_identities(p)
    assert len(issues) == 2 and all(not error for _, error, _ in review.inputs(wiki, p).values())
    with pytest.raises(WikiConflictError, match="同名"):
        publish(wiki, p)
    issue = issues[0]
    with pytest.raises(WikiValidationError):
        resolve_identity(wiki, p, issue, "method:not-present")
    child = resolve_identity(wiki, p, issue, issue["options"][0]["canonical_key"] if choice == "merge" else choice)
    assert not wiki.review_identities(child) and child["review_model"]["change_count"] == 2
    assert wiki.get_proposal(p["proposal_id"])["operations"] == p["operations"]
    assert not wiki.list_pages()["pages"]
    result = publish(wiki, child)
    assert len(result["applied_page_ids"]) == (1 if choice == "merge" else 2)


def test_existing_page_choice_preserves_manual_text_and_guards_revision(wiki):
    before = wiki.save_page({"title": "Index", "page_type": "method", "aliases": ["Catalog"],
                             "content": "Original notes", "summary": "Original summary"}, actor="owner")
    p = stage(wiki, doc_claim(wiki, "Catalog keeps a register.", "a"))
    issue, = wiki.review_identities(p)
    assert not issue["options"][0]["same_name"]
    saved = wiki.save_page({**before, "content": "Updated notes"}, actor="owner", expected_revision=before["revision"])
    with pytest.raises(WikiConflictError):
        resolve_identity(wiki, p, issue, before["canonical_key"])
    issue, = wiki.review_identities(p)
    child = resolve_identity(wiki, p, issue, saved["canonical_key"])
    assert not wiki.get_page(saved["page_id"])["claims"]
    result = publish(wiki, child)
    assert result["applied_page_ids"] == [saved["page_id"]]
    current = wiki.get_page(saved["page_id"])
    assert current["content"] == "Updated notes" and current["summary"] == "Original summary"
    assert len(current["claims"]) == 1


def judged(wiki, p, monkeypatch):
    async def approved(store, batch, **kwargs):
        return [{"id": row["id"], "risk": "low", "reason": "原文支持"} for row in batch], {"model":"mock", "tokens":42}

    monkeypatch.setattr(review, "judge", approved)
    job = wiki.create_job(job_type="wiki_review")
    result = asyncio.run(review.run(wiki, p, job["job_id"], "owner"))
    wiki.update_job(job["job_id"], status="completed", progress=1)
    return result


@pytest.mark.parametrize("other", [False, True])
def test_confirming_already_present_content_retires_only_redundant_draft(wiki, other):
    existing = doc_claim(wiki, "An existing description.", "old", key="existing")
    publish(wiki, stage(wiki, existing))
    page, = wiki.list_pages()["pages"]
    current = wiki.get_page(page["page_id"])
    repeated = deepcopy(existing)
    repeated["page"]["canonical_key"] = "method:second"
    repeated["page"]["claims"][0]["claim_id"] = "repeat"
    ops = [repeated]
    if other:
        ops.append(doc_claim(wiki, "New text.", "b", title="Unrelated", key="separate"))
    p = stage(wiki, *ops)
    issue, = wiki.review_identities(p)
    result = wiki.resolve_review_identity(
        p["proposal_id"], actor="owner", expected_hash=p["proposal_hash"], key=issue["key"],
        fingerprint=issue["fingerprint"], choice=current["canonical_key"])
    assert wiki.get_page(page["page_id"])["revision"] == current["revision"]
    assert wiki.get_proposal(p["proposal_id"])["status"] == "superseded"
    if other:
        op, = wiki.get_proposal(result["proposal_id"])["operations"]
        assert op["page"]["title"] == "Unrelated"
    else:
        assert result["unchanged"] and not result["proposal_id"]


def test_processing_rejects_partial_or_unknown_assessment(wiki, monkeypatch):
    p = stage(wiki, doc_claim(wiki, "One line.", "one"), doc_claim(wiki, "Two.", "two", key="two", title="Two"))
    result = judged(wiki, p, monkeypatch)
    key = next(iter(result["items"]))
    for vote in ({"risk": "unknown"}, None):
        if vote:
            result["items"][key] = vote
        else:
            del result["items"][key]
        review.write(wiki, "review:" + p["proposal_id"], result)
        with pytest.raises(HTTPException, match="请先完成"):
            asyncio.run(review.start(wiki, p["proposal_id"], "owner", {
                "action": "process", "hash": p["proposal_hash"], "job_id": result["job_id"]}))


@pytest.mark.parametrize("choice,expected", [(0, "current"), (1, ""), (-1, ""), (2, None), (False, None)])
def test_model_cannot_suggest_invalid_versions(wiki, monkeypatch, choice, expected):
    async def suggest(*args):
        return {"items": [{"group": 0, "choice": choice, "reason": "建议"}]}
    monkeypatch.setattr(review, "_review_json", suggest)
    packet = [("g", ["current", "alternative"], {"choices": [{"issue": ""}, {"issue": "记录已失效"}]})]
    if expected is None:
        with pytest.raises(ValueError):
            asyncio.run(process._version_advice(wiki, packet))
    else:
        assert asyncio.run(process._version_advice(wiki, packet))["g"]["choice"] == expected


def test_low_only_and_cached_remainder(wiki, monkeypatch):
    a = doc_claim(wiki, "First description.", "a")
    b = doc_claim(wiki, "Second description 25.", "b", key="label", title="Label")
    p = stage(wiki, a, b)
    result = judged(wiki, p, monkeypatch)
    body = {"hash": p["proposal_hash"], "job_id": result["job_id"]}
    outcome = review.approve_low(wiki, p["proposal_id"], "owner", body)
    assert outcome["approved_count"] == 1 and len(wiki.list_pages()["pages"]) == 1
    state = review.state(wiki, outcome["remaining_proposal_id"], "owner")
    vote, = state["review"]["items"].values()
    assert vote["risk"] == "medium" and state["review"]["calls"] == 0
    assert state["policy"] == review.DEFAULT_POLICY


def test_agent_processing_only_saves_verifiable_corrections(wiki, monkeypatch):
    p = seed_materials(wiki)
    previous = judged(wiki, p, monkeypatch)
    before = wiki.list_pages()["pages"]
    seen = []

    async def advise(store, batch, *, attribution):
        assert attribution
        seen.append(batch)
        return {"index": -1, "reason": "不猜测归属", "corrections": [
            {"id": i, "metric": "电导率", "unit": "S/m", "condition": "310 K",
             "value": "18", "error": "", "quote": TABLE.splitlines()[4]}
            for i, row in enumerate(batch["measurements"]) if row["issue"]]}

    monkeypatch.setattr(review, "judge", advise)
    job = wiki.create_job(job_type="wiki_review")
    result = asyncio.run(process.process(wiki, None, p, job["job_id"], "owner", review.DEFAULT_POLICY, previous))
    assert seen and result["applied"] == result["corrections"] == 1, result
    assert result["failed"] == result["assignments"] == 0
    child = wiki.get_proposal(result["proposal_id"])
    assert child["status"] == "pending_review" and wiki.get_proposal(p["proposal_id"])["status"] == "superseded"
    edits = [c for op in child["operations"] for c in op["page"]["claims"]
             if c.get("scope", {}).get("reviewed_edit")]
    fixed, = edits
    assert fixed["scope"]["metrics"][0]["value"] == 18
    assert fixed["scope"]["attribution_pending"] and "99" in fixed["scope"]["reviewed_edit"]["original"]
    assert wiki.list_pages()["pages"] == before
    assert review.state(wiki, child["proposal_id"], "owner")["processed"]["corrections"] == 1


def test_only_unambiguous_table_versions_are_selected(wiki, monkeypatch):
    p = seed_materials(wiki)
    entry = next(op for op in p["operations"] if op["page"]["title"] == "样品 D")
    measurement = next(c for c in entry["page"]["claims"] if (c.get("scope") or {}).get("schema"))
    changed = deepcopy(measurement)
    changed["scope"]["metrics"][0]["value"] = 99
    changed["statement"] = "另一个版本有错误的读数"
    p = stage(wiki, {**entry, "page": {**entry["page"], "claims": [changed]}}, mode="tables", doc=DOC)
    diff, = p["source_review"]["conflicts"]
    assert wiki.verified_review_versions(p) == {diff["id"]: "current"}
    before = wiki.list_pages()["pages"]
    result = wiki.process_review_results(
        p["proposal_id"], actor="owner", expected_hash=p["proposal_hash"], policy=review.DEFAULT_POLICY,
        fixes=[{"kind": "version", "group": diff["id"], "choice": "current"}])
    child = wiki.get_proposal(result["proposal_id"])
    assert result["applied"] == ["version"] and not child["source_review"]["conflicts"]
    remaining = next(c for o in child["operations"] for c in o["page"]["claims"]
                     if c["claim_id"] == measurement["claim_id"])
    assert remaining["evidence_links"] == measurement["evidence_links"]
    assert remaining["scope"]["metrics"][0]["value"] == 15
    assert wiki.list_pages()["pages"] == before


def test_agent_identity_suggestion_is_not_consent(wiki, monkeypatch):
    wiki.save_page({"title": "Catalog", "page_type": "method", "canonical_key": "method:previous"}, actor="owner")
    p = stage(wiki, doc_claim(wiki, "Catalog is a register.", "a"))
    vote = judged(wiki, p, monkeypatch)
    issue, = wiki.review_identities(p)
    calls = []

    async def advice(store, prompt, packet, limit):
        calls.append(packet)
        return {"index": 0, "reason": "建议核对后合并"}

    monkeypatch.setattr(review, "_review_json", advice)
    job = wiki.create_job(job_type="wiki_review")
    for _ in range(2):
        result = asyncio.run(process.process(wiki, None, p, job["job_id"], "owner", review.DEFAULT_POLICY, vote))
        assert result["advice"][issue["fingerprint"]]["choice"] == "method:previous"
        assert result["applied"] == 0 and result["proposal_id"] == p["proposal_id"]
    assert len(calls) == 1
    assert wiki.get_proposal(p["proposal_id"])["status"] == "pending_review"
    with pytest.raises(HTTPException, match="同名"):
        review.approve_low(wiki, p["proposal_id"], "owner", {"hash":p["proposal_hash"], "job_id":vote["job_id"]})


def test_process_retry_continues_without_rechecking_finished_groups(wiki, monkeypatch):
    ops = []
    for i in range(3):
        title = "Entry " + str(i)
        wiki.save_page({"title":title, "page_type":"method", "canonical_key":f"method:existing-{i}"}, actor="owner")
        ops.append(doc_claim(wiki, f"Entry {i} is listed.", str(i), title=title, key=f"new-{i}"))
    p = stage(wiki, *ops)
    vote = judged(wiki, p, monkeypatch)
    attempts = []
    async def advice(store, proposal, issue):
        if len(attempts) == 1:
            attempts.append(issue["key"])
            raise TimeoutError
        attempts.append(issue["key"])
        return {"choice":"", "reason":"需人确认", "calls":1, "verified":False}
    monkeypatch.setattr(process, "identity_advice", advice)
    monkeypatch.setattr(process, "MAX_GROUPS", 2)
    def run():
        return asyncio.run(process.process(wiki, None, p, wiki.create_job(job_type="wiki_review")["job_id"],
                                           "owner", review.DEFAULT_POLICY, vote))
    first = run()
    assert (first["failed"], first["deferred"], len(first["advice"])) == (1, 1, 1)
    retry = run()
    assert (retry["failed"], retry["deferred"], len(retry["advice"])) == (0, 0, 3)
    assert attempts[0] != attempts[1] == attempts[2] and len(attempts) == 4
    assert not run()["checked"] and len(attempts) == 4
    assert "checked_groups" not in review.state(wiki, p["proposal_id"], "owner")["processed"]
    assert wiki.get_proposal(p["proposal_id"])["status"] == "pending_review"
