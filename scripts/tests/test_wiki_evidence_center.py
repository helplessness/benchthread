"""Acceptance cases for Wiki evidence management. Temporary workspaces, no model calls."""
from pathlib import Path
from types import SimpleNamespace
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from plugins.paper_research_workflow.wiki import PaperWikiStore, WikiValidationError, provenance
from tcode_agent.evidence import EvidenceStore as E, build_evidence_record
from tcode_agent.server import wiki_api, wiki_evidence


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    from tcode_agent.evidence import store as es
    from tcode_agent.memory.embedding_provider import EmbeddingProvider

    monkeypatch.setenv("TCODE_EVIDENCE_BACKGROUND_INDEX", "0")
    monkeypatch.setenv("TCODE_EVIDENCE_SEMANTIC_SEARCH", "0")
    monkeypatch.setattr(EmbeddingProvider, "is_enabled", lambda *a, **k: False)
    monkeypatch.setattr(es, "build_embeddings_with_version", lambda texts, **kw: ([[] for _ in texts], ""))
    monkeypatch.setattr(es, "build_embedding_with_version", lambda *a, **k: ([], ""))


@pytest.fixture
def wiki(tmp_path):
    return PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path), vector_search_enabled=False)


@pytest.fixture
def paper(tmp_path):
    pytest.importorskip("reportlab")
    pytest.importorskip("pdfplumber")
    from scripts.tests.seed_wiki_evidence import seed

    return seed(tmp_path)


def add(wiki, eid, text="Archive notes", **kwargs):
    row = build_evidence_record(evidence_id=eid, content=text, defer_embedding=True, **kwargs)
    E.upsert_many([row], workdir=str(wiki.workdir), embed=False)
    return row


def stage(wiki, *eids, origin="paper_library"):
    operations = []
    for n, eid in enumerate(eids):
        claim = {"statement": "Archive entry " + str(n), "origin": origin, "evidence_ids": [eid],
                 "support_status": "supported"}
        operations.append({"type": "upsert_page", "page": {"title": f"Reading {n}", "page_type": "reading",
            "canonical_key": f"read:{n}", "claims": [claim]}})
    return wiki.stage_proposal(operations=operations, created_by="reviewer", trigger_kind="paper_ingest",
                               trigger_doc_ids=["sample"])


def approve(wiki, p, **kwargs):
    return wiki.approve_and_apply_proposal(p["proposal_id"], actor="owner", expected_hash=p["proposal_hash"], **kwargs)


@pytest.mark.parametrize("status", ["stale", "superseded", "retracted"])
def test_lifecycle_is_explicit_and_audited(wiki, status):
    work = str(wiki.workdir)
    add(wiki, "ref")
    old = E.history("ref", workdir=work)["revision"]
    E.touch_many(["ref"], workdir=work)
    assert E.history("ref", workdir=work)["revision"] == old
    E.set_status("ref", status, actor="curator", reason="scan invalid", expected_revision=old, workdir=work)
    add(wiki, "ref", "Revised transcript")
    E.touch_many(["ref", "ref"], workdir=work)
    log = E.history("ref", workdir=work)
    assert log["record"].metadata["use_count"] == 2
    assert log["record"].status == status
    assert log["history"][0]["previous"]["content"] == "Archive notes"
    assert log["history"][1]["actor"] == "curator"
    assert log["history"][1]["reason"] == "scan invalid"
    assert E.browse(workdir=work, status="active")["total"] == 0
    with pytest.raises(ValueError, match="刷新"):
        E.set_status("ref", "active", expected_revision=old, workdir=work)
    E.set_status("ref", "active", expected_revision=log["revision"], workdir=work)
    assert E.statuses(["ref"], workdir=work) == {"ref": "active"}


@pytest.mark.parametrize("origin", ["paper_library", "configured_entity_extraction"])
@pytest.mark.parametrize("change", ["text", "location", "withdraw", "missing"])
def test_proposals_check_live_source_before_publication(wiki, origin, change):
    work = str(wiki.workdir)
    add(wiki, "ref", locator="p1")
    p = stage(wiki, "ref", origin=origin)
    if change == "location":
        add(wiki, "ref", locator="p2")
    elif change == "text":
        add(wiki, "ref", text="new", locator="p1")
    elif change == "missing":
        E.delete_many(["ref"], workdir=work)
    else:
        E.set_status("ref", "retracted", workdir=work)
    with pytest.raises(WikiValidationError, match="原文证据"):
        approve(wiki, p)
    assert wiki.stats()["page_count"] == 0
    assert wiki.get_proposal(p["proposal_id"])["status"] == "pending_review"


def test_partial_approval_keeps_original_snapshot(wiki):
    for eid in ("a", "b"):
        add(wiki, eid)
    p = stage(wiki, "a", "b")
    E.touch_many(["a"], workdir=str(wiki.workdir))
    add(wiki, "b", "Source changed yesterday")
    picks = [{"operation_index": n, "include_operation": not n, "accepted_claim_change_ids":
              [c["change_id"] for c in op["claim_changes"]] if not n else []}
             for n, op in enumerate(p["review_model"]["operations"])]
    result = approve(wiki, p, selection={"operations": picks}, retain_unselected=True)
    assert len(result["applied_page_ids"]) == 1
    assert wiki.stats()["pending_proposal_count"] == 1
    remaining = wiki.get_proposal(result["remaining_proposal_id"])
    with pytest.raises(WikiValidationError, match="版本"):
        approve(wiki, remaining)


def test_large_claim_and_search_pages_do_not_silently_drop_links(wiki):
    work = str(wiki.workdir)
    ids = [f"ref-{i}" for i in range(501)]
    rows = [build_evidence_record(evidence_id=eid, content="Archive notes " + eid,
                                  defer_embedding=True) for eid in ids]
    E.upsert_many(rows, workdir=work, embed=False)
    wiki.save_page({"title":"Index", "claims":[{"claim_id":"index", "statement":"See all records.",
                    "evidence_ids":ids}]}, actor="tester")
    result = wiki.claim_evidence("index")
    assert len(result["evidence"]) == 501 and result["evidence_state"] == "complete"
    assert len(E.statuses(ids, workdir=work)) == 501
    pages = [E.browse(workdir=work, query="ARCHIVE", limit=100, offset=i*100) for i in range(6)]
    assert all(p["total"] == 501 for p in pages)
    assert {item["evidence_id"] for p in pages for item in p["items"]} == set(ids)
    E.delete_many(["ref-499"], workdir=work)
    result = wiki.claim_evidence("index")
    assert result["missing_evidence_ids"] == ["ref-499"] and result["evidence_state"] == "partial"


def test_replace_pdf_blocks_publish_and_repair(paper):
    wiki, lib, doc, eid = paper
    p = stage(wiki, eid)
    path = Path(lib.get_record(doc, sync_evidence=False)["pdf_path"])
    path.write_bytes(path.read_bytes() + b"\n%changed")
    with pytest.raises(WikiValidationError, match="PDF"):
        approve(wiki, p)
    E.delete_many([eid], workdir=str(wiki.workdir))
    assert not wiki_evidence.batch(wiki, lib, ["reading-alpha"])["complete"]
    with pytest.raises(ValueError, match="版本"):
        lib.rebuild_evidence(doc, visuals=True)
    assert wiki.claim_evidence("reading-alpha")["evidence_state"] == "missing"


def test_real_coverage_withdrawal_and_repair(paper):
    w, lib, doc, eid = paper
    work = str(w.workdir)
    def covered():
        return wiki_evidence.inventory(w, lib, doc_id=doc)["coverage"]
    ready = covered()["synced_chunks"]
    stated = w.claim_evidence("reading-alpha")
    assert stated["evidence_state"] == "complete" and ready > 0
    assert stated["evidence"][0]["wiki_anchor"]["cell"] == "24"
    E.delete_many([eid], workdir=work)
    assert covered()["synced_chunks"] == ready - 1
    assert wiki_evidence.diagnose(w)["by_code"]["unknown_evidence_id"] == 1
    fixed = wiki_evidence.batch(w, lib, ["reading-alpha", "unknown"])
    assert fixed["complete"] == 1 and fixed["items"][1]["state"] == "failed"
    assert covered()["synced_chunks"] == ready
    E.set_status(eid, "retracted", workdir=work)
    lib.rebuild_evidence(doc, visuals=True)
    lib.get_record(doc)
    assert covered()["inactive"] == 1 and covered()["synced_chunks"] == ready - 1
    assert w.claim_evidence("reading-alpha")["effective_support_status"] == "retracted"
    assert eid in lib.ensure_evidence_for_references(doc, chunk_ids=[eid[6:]])["inactive_evidence_ids"]
    assert not wiki_evidence.batch(w, lib, ["reading-alpha"])["complete"]
    assert wiki_evidence.diagnose(w)["by_code"]["claim_evidence_retracted"] == 1
    E.set_status(eid, "active", workdir=work)
    assert w.claim_evidence("reading-alpha")["evidence_state"] == "complete"


def test_on_demand_drains_omitted_and_handles_stalled_batches():
    keys = [str(i) for i in range(501)]
    def ensure(doc_id, *, chunk_ids):
        return {"omitted_chunk_ids": chunk_ids[200:], "processed_count": len(chunk_ids[:200]),
                "chunk_evidence_ids": {key: "paper:" + key for key in chunk_ids[:200]}}
    done = provenance.ensure_references(ensure, "doc", chunk_ids=keys + ["1"])
    assert not done["capped"] and done["batches"] == 3 and done["processed_count"] == 501
    assert len(done["chunk_evidence_ids"]) == 501
    stuck = provenance.ensure_references(lambda d, **kw: {"omitted_chunk_ids":keys}, "doc", chunk_ids=keys)
    assert stuck["error"] and stuck["capped"] and stuck["batches"] == 1


def test_full_width_quote_page_ambiguity_and_uncertainty():
    def page(left, right):
        return {"page":1, "source_pages":[1, 2], "page_span":[1, 2],
                "text":left + "\n\n" + right, "source_offsets":[
                    {"page":i, "start_char":20, "end_char":20 + len(text)}
                    for i, text in enumerate([left, right], 1)]}
    scope = {"source_quote":"ABC"}
    assert provenance.locate_chunk(scope, page("intro", "ＡＢＣ"))["page"] == 2
    span = provenance.locate_chunk(scope, page("ABC", "abc"))
    assert not span["page"] and span["issue"] == "page_ambiguous"
    assert provenance.locate_chunk(scope, page("X", "Y"))["issue"] == "quote_not_found"
    row = "| Alpha | 24 | 24 ± 2 |"
    chunk = {"text":"| Name | Start | End |\n|---|---|---|\n" + row, "table_alignment_status":"aligned"}
    metric = {"value":24}
    data = {"source_quote":row, "metrics":[metric]}
    assert provenance.table_anchor(chunk, data)["issue"] == "table_value"
    metric.update(metric="End")
    assert provenance.table_anchor(chunk, data)["column_index"] == 3
    metric.update(value=2)
    assert "column_index" not in provenance.table_anchor(chunk, data)
    assert not provenance._numeric_match("1.2 × 10⁻²", 1.2)
    assert provenance._numeric_match("1.2 × 10⁻²", 0.012)
    chunk["table_alignment_status"] = "unknown"
    assert provenance.table_anchor(chunk, data)["issue"] == "table_alignment"


def test_cross_paper_difference_is_not_a_verdict():
    def sample(doc, value, unit="s"):
        return {"claim_id": doc, "page_id":"one", "evidence_state":"complete", "opposing_evidence_ids":[],
            "evidence_warnings":[], "scope":{"source_doc_id":doc,
            "metrics":[{"metric":"Duration", "value":value, "unit":unit}]}}
    a, b, c, d = sample("a", 2), sample("b", 2.0), sample("c", 3, "ms"), sample("d", 3)
    provenance.compare_measurements([a,b,c])
    assert not a["evidence_warnings"]
    provenance.compare_measurements([a,b,c,d])
    assert a["compare_claim_ids"] == ["d"] and not c["evidence_warnings"]
    assert d["evidence_warnings"] == ["cross_paper_difference"]


def test_management_routes_and_recovery_job(paper, monkeypatch):
    w, lib, doc, eid = paper
    app = FastAPI()
    app.include_router(wiki_api.router)
    owner = SimpleNamespace(user_id="signed-in-owner")
    monkeypatch.setattr(wiki_api, "_paper_wiki_store_for_request", lambda *_, **kwargs: (w, owner))
    path = "/api/paper-wiki/evidence-center/"
    with TestClient(app) as client:
        for action in ("list", "detail", "status", "check", "sync", "repair", "bookmark"):
            assert client.post(path+action, json={"source_id":"shared"}).status_code == 403
            assert client.post(path+action+"?source_id=shared", json={}).status_code == 403
        listing = client.post(path+"list", json={"doc_id":doc, "limit":1, "query":"alpha"}).json()
        assert listing["total"] and len(listing["items"]) == 1
        assert listing["coverage"]["synced_chunks"] and listing["coverage"]["pages"]
        detail = client.post(path+"detail", json={"evidence_id":eid}).json()
        assert detail["references"][0]["claim_id"] == "reading-alpha"
        mark = {"evidence_id": eid, "saved": True}
        for _ in range(2):
            assert client.post(path+"bookmark", json=mark).json() == mark
        saved = client.post(path+"list", json={"saved_only": True}).json()
        assert saved["total"] == saved["saved_total"] == 1 and saved["items"][0]["saved"]
        after = client.post(path+"detail", json=mark).json()
        assert after["saved"] and not after["changed_since_save"] and after["revision"] == detail["revision"]
        assert client.post(path+"bookmark", json={**mark,"saved":"false"}).status_code == 400
        assert not client.post(path+"bookmark", json={**mark,"saved":False}).json()["saved"]
        body = {"evidence_id":eid, "revision":detail["revision"], "status":"stale", "actor":"spoof"}
        assert client.post(path+"status", json=body).status_code == 400
        body["reason"] = "check page"
        first = client.post(path+"status", json=body)
        assert first.status_code == 200, first.text
        assert first.json()["history"][0]["actor"] == owner.user_id
        assert client.post(path+"status", json=body).status_code == 409
        assert client.post(path+"check", json={}).json()["by_code"]["claim_evidence_stale"] == 1
        assert client.post(path+"repair", json={"claim_ids":["one"] * 51}).status_code == 400
        assert client.post(path+"sync", json={"doc_id":"not-a-document"}).status_code == 404
        queued = client.post(path+"sync", json={"doc_id":doc,"visuals":True})
        assert queued.status_code == 200, queued.text
        until = time.monotonic() + 10
        while time.monotonic() < until:
            job = w.get_job(queued.json()["job_id"])
            if job["status"] not in {"running", "queued"}:
                break
            time.sleep(.025)
        assert job["status"] == "completed", job
        assert job["result"]["visual_record_count"] > 0
        assert E.get(eid, workdir=str(w.workdir)).status == "stale"


def test_preview_failure_keeps_good_assets(paper, monkeypatch):
    wiki, lib, doc, eid = paper
    before = lib.get_record(doc, sync_evidence=False)["visual_artifacts"]
    path = Path(before["page_images"][0]["image_path"])
    expected = path.read_bytes()
    monkeypatch.setattr(lib, "_build_visual_artifacts", lambda **kw: {"errors": ["test"]})
    with pytest.raises(ValueError, match="保留"):
        lib.rebuild_evidence(doc, visuals=True)
    assert path.read_bytes() == expected
    assert lib.get_record(doc, sync_evidence=False)["visual_artifacts"] == before
    assert wiki.claim_evidence("reading-alpha")["evidence_state"] == "complete"


def test_type_grant_and_archive_filter_and_preview(paper, monkeypatch):
    from tcode_agent.server.wiki_shares import WikiShareScope

    w, _, doc, eid = paper
    access = SimpleNamespace(store=w, scope=None)
    monkeypatch.setattr(wiki_api, "_paper_wiki_access_for_request", lambda *args, **kw: access)
    app = FastAPI()
    app.include_router(wiki_api.router)
    claim = w.claim_evidence("reading-alpha")["claim"]
    body = {"evidence_ids":[eid, "private-ref"], "preview":{
        "quote":claim["scope"]["source_quote"], "metric":claim["scope"]["metrics"][0]}}
    path = "/api/paper-wiki/evidence"
    add(w, "private-ref")
    with TestClient(app) as client:
        response = client.post(path, json=body).json()
        assert response["evidence"][0]["wiki_anchor"]["column_index"] == 2
        assert client.post(path, json={"evidence_ids":[eid] * 501}).status_code == 413
        access.scope = WikiShareScope("shared","tenant","owner","space",frozenset(),frozenset(["reading"]),())
        link = "/api/paper-wiki/claims/reading-alpha/evidence?source_id=shared"
        result = client.get(link)
        assert result.status_code == 200, result.text
        assert "source_path" not in result.json()["evidence"][0]
        granted = client.post(path, json={**body,"source_id":"shared"}).json()
        assert granted["requested_evidence_ids"] == [eid]
        assert "wiki_anchor" not in granted["evidence"][0]  # untrusted ad-hoc preview ignored
        w.archive_page(claim["page_id"], actor="owner")
        assert client.get(link).status_code == 404
        assert client.post(path, json=body).json()["evidence"] == []


def test_agent_get_page_downgrades_withdrawn_support(wiki):
    import asyncio
    from plugins.paper_research_workflow.plugin import PaperWikiGetPageTool
    from tcode_agent.tools.base import ToolContext

    add(wiki, "ref")
    page = wiki.save_page({"title":"Reader", "claims":[{"claim_id":"c", "statement":"First observation.",
        "support_status":"supported", "evidence_ids":["ref"]}]}, actor="reviewer", origin="compiler")
    work = str(wiki.workdir)
    E.set_status("ref","retracted",workdir=work)
    tool = PaperWikiGetPageTool(SimpleNamespace(library_wiki_enabled=True, wiki_store=lambda _: wiki))
    context = ToolContext("session","answer","paper_auto_coordinator",None, call_id="read",extra={"workdir":work})
    result = asyncio.run(tool.execute({"page_id":page["page_id"]}, context))
    assert "证据已停用" in result.output and "[retracted]" in result.output
    assert result.metadata["claims"][0]["support_status"] == "retracted"
    assert wiki.get_page(page["page_id"])["claims"][0]["support_status"] == "supported"


def test_imported_and_late_previews_and_inactive_filter(paper):
    w, lib, doc, eid = paper
    work = str(w.workdir)
    raw = lib.get_record(doc,sync_evidence=False)
    pdf = raw["pdf_path"]
    sha = raw["sha256"]
    for name, metadata in [
        ("imported",{"extraction_source":True, "source_sha256":sha}),
        ("late",{"paper_doc_id":doc,"asset_sha256":{pdf:sha}}),
        ("another-version",{"extraction_source":True,"source_sha256":"other"}),
    ]:
        add(w, name, source_type="paper",source_path=pdf,metadata=metadata, citations=[{"page":2,"doc_id":doc}],
            artifact_refs={"doc_id":doc})
    E.set_status("late","stale",workdir=work)
    before = E.history("late",workdir=work)["revision"]
    lib.rebuild_evidence(doc,visuals=True)
    for name in ("late","imported"):
        assert Path(E.get(name,workdir=work).artifact_refs["page_image_path"]).is_file()
    assert "page_image_path" not in E.get("another-version",workdir=work).artifact_refs
    assert E.history("late",workdir=work)["revision"] == before
    assert lib._filter_citable([{"evidence_id":"late"}, {"evidence_id":eid},
                                 {"evidence_id":"lost", "citation_marker":"lost","label":"x"}],
                                "chunk_id") == [{"evidence_id":eid}, {"label":"x"}]


def test_link_only_proposal_cannot_skip_validation(wiki):
    add(wiki,"ref")
    op = {"type":"upsert_page","page":{"title":"Link test", "page_type":"reading",
        "claims":[{"statement":"See archive", "evidence_links":[{"evidence_id":"ref","relation":"supports"}]}]}}
    p = wiki.stage_proposal(operations=[op],trigger_kind="paper_ingest",created_by="tester", trigger_doc_ids=[])
    assert p["validation"]["evidence_snapshot"]["ref"]
    E.set_status("ref","superseded",workdir=str(wiki.workdir))
    with pytest.raises(WikiValidationError, match="原文证据"):
        approve(wiki,p)


def test_missing_image_and_deduplicated_document_hash(paper,monkeypatch):
    w, lib, doc, eid = paper
    raw = lib.get_record(doc,sync_evidence=False)
    visual = raw["visual_artifacts"]
    page = Path(visual["page_images"][0]["image_path"])
    page.unlink()
    coverage = wiki_evidence.inventory(w,lib,doc_id=doc)["coverage"]
    assert coverage["errors"] == 1 and coverage["pages"] == len(visual["page_images"]) - 1
    lib.rebuild_evidence(doc, visuals=True)
    assert page.is_file()
    reread = lib.get_record(doc,sync_evidence=False)["visual_artifacts"]
    assert Path(reread["visual_manifest_path"]).is_file() and ".preview-" not in str(reread)
    real = provenance.hashlib.file_digest
    calls = []
    def tracked(stream, algo):
        calls.append(1)
        return real(stream, algo)
    monkeypatch.setattr(provenance.hashlib,"file_digest",tracked)
    p = stage(w,eid,eid)
    assert len(approve(w,p)["applied_page_ids"]) == 2
    assert len(calls) == 1


def test_same_source_reading_context_and_contradiction(wiki):
    add(wiki,"ref")
    add(wiki,"counter")
    page = wiki.save_page({"title":"Sources", "claims":[
        {"claim_id":"background", "statement":"Context", "support_status":"supported",
         "evidence_links":[{"evidence_id":"ref","relation":"context_only"}]},
        {"claim_id":"mixed", "statement":"Multiple reports", "support_status":"supported",
         "evidence_links":[{"evidence_id":"ref","relation":"supports"},
                           {"evidence_id":"counter","relation":"contradicts"}]}]},
        actor="owner", origin="compiler")
    projected = wiki.live_claims(page["claims"])
    assert projected[0]["effective_support_status"] == "partially_supported"
    assert projected[0]["evidence_state"] == "complete"
    assert projected[1]["effective_support_status"] == "conflicting"
    assert "contradiction" in projected[1]["evidence_warnings"]
    assert wiki.claim_evidence("mixed")["effective_support_status"] == "conflicting"
    assert wiki_evidence.diagnose(wiki)["counts"] == {"info":1, "warning":1, "error":0}


def test_real_library_batches_and_visual_budget(paper):
    wiki, library, doc, _ = paper
    record = library.get_record(doc, sync_evidence=False)
    keys = [f"{doc}:archive:{index}" for index in range(501)]
    record["l2_chunks"] = [
        {"chunk_id": key, "text": f"Archive excerpt {index}.", "page": 1}
        for index, key in enumerate(keys)
    ]
    library._write_record(doc, record)
    result = provenance.ensure_references(library.ensure_evidence_for_references, doc, chunk_ids=keys)
    assert not result["capped"] and result["batches"] == 3
    assert result["created_count"] == 501 and result["missing_count"] == 0
    expected = {"paper:" + key for key in keys}
    assert expected == set(E.statuses(expected, workdir=str(wiki.workdir)))
    _, summary = library._sync_evidence_for_record({
        **record, "l2_chunks": [], "l2_facts": [],
        "visual_artifacts": {"page_images": [
            {"page": i, "image_path": f"/example/page-{i}.png"} for i in range(1, 6)
        ]},
    }, max_visual_records=2, embed=False)
    assert summary["visual_record_count"] == 2 and summary["visual_truncated"]
    assert len(summary["visual_refs"]) == 2


def test_reading_does_not_invalidate_search_index(wiki):
    work = str(wiki.workdir)
    add(wiki, "stable")

    def revision():
        with E._open(work) as db:
            return int(db.execute("SELECT value FROM evidence_meta WHERE key='revision'").fetchone()[0])

    start = revision()
    assert E.touch_many(["stable"], workdir=work) == 1
    assert revision() == start
    E.set_status("stable", "stale", workdir=work)
    assert revision() > start


def test_bookmark_one_source_on_demand(paper, monkeypatch):
    w, lib, doc, eid = paper
    work = str(w.workdir)
    ref = eid.removeprefix("paper:")
    E.delete_many([eid], workdir=work)
    before = E.browse(workdir=work)["total"]
    body = {"kind": "chunk", "ref": ref}
    sent = []
    original = lib.ensure_evidence_for_references

    def ensure(doc_id, **kwargs):
        sent.append(kwargs)
        return original(doc_id, **kwargs)

    monkeypatch.setattr(lib, "ensure_evidence_for_references", ensure)
    result = wiki_evidence.bookmark_source(w, lib, doc, body)
    assert result == {"evidence_id":eid, "saved":True}
    assert sent == [{"chunk_ids": [ref], "max_references":1, "embed":False}]
    assert E.browse(workdir=work)["total"] == before + 1
    assert E.saved_ids([eid],workdir=work)==[eid]
    assert wiki_evidence.bookmark_source(w, lib, doc, body) == result
    assert len(sent) == 1
    assert not E.saved_ids([eid],workdir=str(w.workdir/"other"))
    E.set_status(eid, "retracted", reason="test", workdir=work)
    with pytest.raises(wiki_api.HTTPException):
        wiki_evidence.bookmark_source(w, lib, doc, body)
    assert E.get(eid, workdir=work).status == "retracted"
    with pytest.raises(wiki_api.HTTPException):
        wiki_evidence.bookmark_source(w, lib, doc, {"kind":"chunk","ref":"another-document"})
    E.delete_many([eid],workdir=work)
    assert E.saved_ids([eid],workdir=work)==[]
