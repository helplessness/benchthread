"""Owner-only read/preview/commit round trips on isolated, synthetic data."""
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from plugins.paper_research_workflow.wiki import measurements as m, provenance
from tcode_agent.server.paper_wiki_loader import paper_wiki_module
from plugins.paper_research_workflow.wiki import reconciliation as rr
from scripts.tests.test_wiki_evidence_center import offline  # noqa: F401
from tcode_agent.evidence import EvidenceStore as E, build_evidence_record
from tcode_agent.server import wiki_review, wiki_api

PATH = "/api/paper-wiki/verification/"


def reading(cell="24", unit="mm", value=24, error="", condition="", label="Alpha", metric="长度",
            header="长度 (mm)", notes="", caption="", col="宽度 (mm)", peer="16"):
    quote = f"| {label} | {cell} | {peer} |"
    chunk = {"chunk_id": "archive-table", "kind": "table_chunk", "page": 1,
             "table_id": "table-A", "table_alignment_status": "aligned",
             "text": f"| Name | {header} | {col} |\n{quote}", "caption": caption, "footnotes": [notes]}
    scope = {"source_chunk_id": chunk["chunk_id"], "source_doc_id": "doc", "entity_name": label,
             "entity": {"title": label, "canonical_key": ""}, "entity_type": "material", "schema": m.SCHEMA,
             "metrics": [{"metric": metric, "value": value, "unit": unit}], "measurement": {"error": error},
             "conditions": condition, "attribution_pending": True, "source_quote": quote}
    return scope, chunk


def inspect(**kwargs):
    s, c = reading(**kwargs)
    return m.verify(s, c, provenance.locate_chunk(s, c))


def test_match_cell_does_not_vote_on_support():
    assert not inspect(peer="24")
    assert inspect(peer="24", col="长度 (mm)")
    assert inspect(cell="24 ± 5", value=5)
    assert inspect(cell="24 ± 5")
    assert not inspect(cell="24 ± 5", error="5")
    assert not inspect(cell="(24 ± 5) × 10⁻³", unit="10^-3 mm", error="5")
    assert inspect(cell="(24 ± 5) × 10⁻³", unit="mm", error="5")
    assert inspect(cell="24 × 10²", value=102)
    assert inspect(cell="24 × 10²", value=2)
    assert not inspect(cell="24 × 10²", value=2400)
    assert inspect(cell="24 (25)", value=25)
    assert not inspect(cell="24 (25)", value=25, condition="50 K", notes="Values in parentheses at 50 K.")
    assert inspect(cell="24 (25)", value=24, condition="50 K", notes="Values in parentheses at 50 K.")
    assert inspect(cell="24 to 40")
    assert inspect(unit="Mm")
    assert inspect(cell="24", header="长度 (×10⁻² mm)")


def test_only_matching_footnotes_are_removed_for_sample_lookup():
    from plugins.paper_research_workflow.wiki.table_reading import sample_label

    scope, chunk = reading(label="Alpha‡", notes="‡ With 1 g.")
    location = provenance.locate_chunk(scope, chunk)
    assert sample_label("Alpha‡", chunk, location) == "Alpha"
    assert sample_label("Alpha‡", dict(chunk, footnotes=["* With 1 g."]), location) == "Alpha‡"
    assert sample_label("Alpha‡", chunk, dict(location, issue="table_value")) == "Alpha‡"
    assert sample_label("Beta‡", chunk, location) == "Beta‡"
    assert sample_label("Alpha*", chunk, location) == "Alpha*"
    assert location["row"][0] == scope["entity_name"] == "Alpha‡"


def test_header_units_and_marks_are_checked_independently():
    opts = dict(header="Depth (mm)*", col="Depth (mm)†", metric="Depth†")
    assert inspect(**opts)
    assert not inspect(**opts, peer="24")
    assert inspect(**opts, peer="24", unit="cm")
    assert not inspect(label="Alpha‡", notes="* At 50 K.\n‡ At 10 K.", condition="10 K")
    assert inspect(label="Alpha‡", notes="* At 50 K.\n‡ At 10 K.", condition="50 K")
    assert inspect(label="Alpha", notes="‡ At 10 K.", condition="10 K")
    assert inspect(condition="16", peer="16")


def test_shared_units_and_parentheses_are_scoped_to_metric_and_notes():
    caption = "Depth (mm) values were recorded at 30 K. Values at 10 K are in parentheses."
    opts = dict(header="DepthA *", metric="DepthA *", cell="24 (25)", notes="* With 50 mg.")
    assert not inspect(**opts, caption=caption, condition="30 K, 50 mg")
    assert not inspect(**opts, caption=caption, value=25, condition="10 K, 50 mg")
    assert inspect(**opts, caption=caption, condition="10 K, 50 mg")
    assert inspect(**opts, caption=caption, value=25, condition="50 mg")
    assert inspect(**opts, caption=caption, value=25, condition="30 K, 50 mg")
    assert inspect(**opts, caption=caption.replace("Depth", "Width"), condition="30 K")
    assert inspect(**opts, caption=caption.replace("mm", "mM"), condition="30 K")
    assert inspect(**opts, caption="Recorded at 30 K with 50 mm reference.", condition="30 K")
    assert inspect(metric="DepthA", header="DepthA (cm)", caption=caption)


@pytest.fixture
def archive(tmp_path, monkeypatch, offline):
    w = paper_wiki_module().PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path), vector_search_enabled=False)
    w.save_entity_type("material", "材料", actor="fixture")
    w.review_entity_type("material", "approved", actor="fixture", expected_status="pending")
    w.save_entity_extraction("material", {"enabled": True, "description": "提取材料", "standalone": True,
                                         "fields": []}, actor="fixture")
    data = []
    claims = []
    for i, name in enumerate(("Alpha", "代称", "代称")):
        scope, chunk = reading(label=name, caption="Archive of Alpha.") if i < 2 else reading(label=name, value=240)
        eid = f"record-{i}"
        data.append(build_evidence_record(evidence_id=eid, content=chunk["text"], source_id="doc", kind="paper_chunk",
                    metadata={"paper_doc_id": "doc", "paper_chunk": chunk}, defer_embedding=True))
        claims.append({"claim_id": f"claim-{i}", "origin": rr.ORIGIN, "statement": f"{name}: {i}", "scope": scope,
                       "evidence_ids": [eid], "evidence_links": [{"evidence_id": eid, "relation": "context_only"}],
                       "support_status": "partially_supported"})
    E.upsert_many(data, workdir=str(w.workdir), embed=False)
    paper = w.save_page({"page_type": "paper", "title": "Archive", "claims": claims, "canonical_key": "paper:doc",
                         "source_doc_ids": ["doc"]}, actor="fixture", origin="compiler")
    alpha = w.save_page({"title": "Alpha", "canonical_key": "material:alpha", "page_type": "material",
                         "source_doc_ids": ["doc"], "summary": "摘要"}, actor="fixture", origin="compiler")
    w.save_page({"title": "Other", "canonical_key": "material:other", "page_type": "material",
                 "source_doc_ids": ["other-doc"]}, actor="fixture", origin="compiler")
    app = FastAPI()
    app.include_router(wiki_api.router)
    monkeypatch.setattr(wiki_api, "_paper_wiki_store_for_request",
                        lambda *a, **k: (w, SimpleNamespace(user_id="owner")))
    monkeypatch.setattr(wiki_api, "_wiki_page_has_active_share", lambda *a: False)
    monkeypatch.setattr(wiki_api, "_schedule_paper_wiki_vector_rebuild", lambda *a, **k: None)
    with TestClient(app) as client:
        scan = client.post(PATH+"scan", json={})
        assert scan.status_code == 200, scan.text
        yield w, client, scan.json(), paper["page_id"], alpha["page_id"]


def pick(scan, n):
    row = scan["items"][n]
    return {"id": row["id"], "version": row["version"], "target": scan["options"]["doc"][0]["target"]}


def test_batch_diff_and_undo_preserve_cross_references(archive):
    w, client, s, p, a = archive
    assert len(s["items"]) == s["checked"] == 3 and len(s["options"]["doc"]) == 1
    assert s["items"][0]["direct"] and not s["items"][1]["choice"]
    assert s["items"][2]["pending"] and s["items"][2]["issue"]
    assert s["items"][2]["must_edit"]
    edits = [pick(s, i) for i in range(3)]
    data = {"decisions": edits, "confirmed": True}
    assert client.post(PATH+"apply", json=data).status_code == 400
    assert len(w.get_page(p)["claims"]) == 3
    edits[2]["correction"] = {**s["items"][2]["fields"], "value": "24"}
    # Two observations with identical location would be duplicates.
    data["decisions"] = [edits[0], edits[2]]
    res = client.post(PATH+"apply", json=data)
    assert res.status_code == 200, res.text
    assert w.get_page(a)["summary"] == "摘要"
    assert [c["claim_id"] for c in w.get_page(a)["claims"]] == ["claim-0", "claim-2"]
    assert w.get_page(a)["claims"][0]["evidence_links"][0]["relation"] == "context_only"
    assert w.get_page(p)["evidence_ids"] == ["record-1"]
    assert w.claim_evidence("claim-0")["claim"]["page_id"] == a
    assert client.post(PATH+"apply", json=data).status_code == 409
    result = res.json()
    undo = "/api/paper-wiki/proposals/" + result["proposal_id"] + "/review"
    body = {"action": "undo", "approval_hash": result["approval_hash"]}
    assert client.post(undo, json=body).status_code == 200
    assert w.get_page(a)["claims"] == []
    assert w.claim_evidence("claim-0")["claim"]["page_id"] == p
    assert len(w.get_page(p)["claims"]) == 3
    assert client.post(undo, json=body).status_code == 409


def test_immutable_check_and_permission(archive, monkeypatch):
    w, client, s, p, a = archive
    for action in ("scan", "suggest", "apply"):
        assert client.post(PATH+action, json={"source_id": "other"}).status_code == 403
    item = pick(s, 0)
    body = {"decisions": [item], "confirmed": True}
    assert client.post(PATH+"apply", json={**body, "automatic": True}).status_code == 409
    monkeypatch.setattr(wiki_api, "_wiki_page_has_active_share", lambda page, ctx: page["page_id"] == a)
    assert client.post(PATH+"apply", json=body).status_code == 409
    monkeypatch.setattr(wiki_api, "_wiki_page_has_active_share", lambda *a: False)
    E.set_status("record-0", "retracted", reason="test", workdir=str(w.workdir))
    assert client.post(PATH+"apply", json=body).status_code == 409
    assert len(w.get_page(p)["claims"]) == 3


def test_model_cost_and_validation(archive, monkeypatch):
    w, client, s, p, a = archive
    calls = []

    async def fake(_, batch, *, attribution):
        calls.append(batch)
        assert attribution and len(batch["choices"]) == 1 and "Other" not in str(batch)
        assert "摘要" not in str(batch)
        return {"index": 0, "reason": "参见表注", "corrections": [{"id": 0, **s["items"][2]["fields"], "value": "88"}]}

    monkeypatch.setattr(wiki_review, "judge", fake)
    data = {"items": [pick(s, 1)]}
    for cost in [1, 0]:
        res = client.post(PATH+"suggest", json=data)
        assert res.status_code == 200, res.text
        assert res.json()["calls"] == cost and res.json()["option"]["title"] == "Alpha"
        assert res.json()["named_in_sources"] is True
    assert len(calls) == 1 and calls[0]["sources"][0]["caption"] == "Archive of Alpha."
    assert client.post(PATH+"suggest", json={"items": [pick(s, 2)]}).json()["corrections"] == {}
    assert len(w.get_page(p)["claims"]) == 3
    wiki_review.write(w, wiki_review.POLICY, {"mode": "manual"})
    assert client.post(PATH+"suggest", json=data).status_code == 403


def test_malformed_model_output_stops_without_retry_or_cache(archive, monkeypatch):
    from tcode_agent import providers

    w, client, scan, paper, alpha = archive
    events = []

    class InvalidProvider:
        async def chat(self, messages, *, tools, max_tokens):
            events.append(("chat", len(messages), tools, max_tokens))
            return SimpleNamespace(content="invalid json", tool_calls=[], usage=None)

        async def close(self):
            events.append("closed")

    def create(*, workdir, single_attempt):
        assert workdir == str(w.workdir) and single_attempt
        return InvalidProvider()

    monkeypatch.setattr(providers, "create_provider", create)
    data = {"items":[pick(scan, 1)]}
    assert client.post(PATH+"suggest", json=data).status_code == 503
    assert events == [("chat", 2, None, 800), "closed"]
    assert len(w.get_page(paper)["claims"]) == 3 and not w.get_page(alpha)["claims"]

    async def unsure(_, batch, *, attribution):
        return {"index": -1, "reason": "来源不足", "corrections": []}

    monkeypatch.setattr(wiki_review, "judge", unsure)
    retry = client.post(PATH+"suggest", json=data).json()
    assert retry["calls"] == 1 and not retry["cached"]
    assert not retry["option"] and not retry["named_in_sources"]


def test_direct_approval_requires_current_authorization(archive):
    w, client, s, p, a = archive
    wiki_review.write(w, wiki_review.POLICY, {"mode": "auto", "types": ["material"], "version": "r1", "actor": "owner"})
    body = {"decisions": [{**pick(s, 0), "policy_version": "r1"}], "confirmed": True, "automatic": True}
    assert client.post(PATH+"apply", json=body).status_code == 200


ANSWER = "/api/paper-wiki/evidence-center/"


def test_chat_source_collection_and_review_are_separate(archive):
    w, client, _, _, alpha = archive
    work = str(w.workdir)
    ids = ["src1", "src2"]
    E.upsert_many([build_evidence_record(evidence_id=eid, title=eid, content="sample value",
                                         source_type="file", locator="Row 1")
                   for eid in ids], workdir=work, embed=False)
    for op in ("answer-sources", "answer-pages", "save-sources", "propose-answer"):
        assert client.post(ANSWER + op, json={"source_id": "shared"}).status_code == 403
    sources = client.post(ANSWER+"answer-sources", json={"ids": [*ids, ids[0], "missing", "record-0"]}).json()
    assert sources["unavailable"] == 1 and len(sources["items"]) == 3
    rows = [r for r in sources["items"] if r["can_cite"]]
    assert [i["id"] for i in rows] == ids
    assert client.post(ANSWER+"answer-sources",json={"ids":ids,"expand":True}).status_code == 400
    assert client.post(ANSWER+"answer-sources",json={"ids":ids[:1],"expand":True}).json()["items"] == rows[:1]
    assert not client.post(ANSWER+"answer-sources", json={}).json()["items"]
    stale = [rows[0], {**rows[1], "version": "different"}]
    assert client.post(ANSWER+"save-sources", json={"sources": stale}).status_code == 409
    assert not E.saved_ids(ids, workdir=work)
    for _ in range(2):
        assert client.post(ANSWER+"save-sources", json={"sources": rows}).json() == ids
    assert client.post(ANSWER+"answer-sources", json={}).json()["total"] == 2
    assert not w.get_page(alpha)["claims"]
    page, = client.post(ANSWER+"answer-pages", json={"query": "alpha"}).json()["items"]
    assert set(page) == {"title", "page_id", "page_type", "revision", "type_label"}
    assert page["type_label"] == "材料"
    body = {**page, "statement": "A sample note.", "sources": rows}
    for change in ({"revision": 9}, {"sources": stale}, {"sources": [sources["items"][-1]]}):
        assert client.post(ANSWER+"propose-answer", json={**body, **change}).status_code == 409
    original = client.post(ANSWER+"propose-answer", json=body)
    assert original.status_code == 200, original.text
    assert original.json()["status"] == "pending_review"
    pid = original.json()["proposal_id"]
    assert client.post(ANSWER+"propose-answer", json=body).json()["proposal_id"] == pid
    assert not w.get_page(alpha)["claims"]
    p = w.get_proposal(pid)
    change, = p["review_model"]["operations"][0]["claim_changes"]
    selection = {"operations":[{"operation_index":0, "include_operation":True,
                                "accepted_claim_change_ids":[change["change_id"]]}]}
    w.approve_and_apply_proposal(pid, actor="owner", expected_hash=p["proposal_hash"], selection=selection)
    claim, = w.get_page(alpha)["claims"]
    assert claim["support_status"] == "manual_unverified"
    assert claim["evidence_ids"] == ids
    assert all(l["relation"] == "context_only" for l in w.claim_evidence(claim["claim_id"])["links"])
    assert E.browse(workdir=work,query="A sample note.")["total"] == 0


def test_answer_does_not_publish_changed_sources(archive):
    w, client, _, _, alpha = archive
    def save_text(text):
        record = build_evidence_record(evidence_id="source-A", title="Reading", content=text,
                                       source_type="file", locator="Row 1")
        E.upsert_many([record], workdir=str(w.workdir), embed=False)
    save_text("Original reading")
    page, = client.post(ANSWER+"answer-pages", json={"query":"alpha"}).json()["items"]
    source, = client.post(ANSWER+"answer-sources", json={"ids":["source-A"]}).json()["items"]
    result = client.post(ANSWER+"propose-answer", json={**page, "statement":"Review this reading.",
                                                         "sources":[{**source, "relation":"supports"}]})
    proposal = w.get_proposal(result.json()["proposal_id"])
    change, = proposal["review_model"]["operations"][0]["claim_changes"]
    selected = {"operations":[{"operation_index":0, "include_operation":True,
                               "accepted_claim_change_ids":[change["change_id"]]}]}
    save_text("Revised reading")
    with pytest.raises(paper_wiki_module().WikiValidationError, match="证据版本已变化"):
        w.approve_and_apply_proposal(proposal["proposal_id"], actor="owner",
                                     expected_hash=proposal["proposal_hash"], selection=selected)
    assert not w.get_page(alpha)["claims"]
    assert w.get_proposal(proposal["proposal_id"])["status"] == "pending_review"


def test_scaled_measurement_and_error_require_explicit_matching_exponents():
    pair = "(2.6 ± 0.1) × 10⁻³"
    expected = ("0.0026", "0.0001")
    assert m.parse_number(pair) == expected
    assert m.parse_number(pair, "±0.1 × 10^-3") == expected
    assert m.parse_number("2.6 × 10−3", "0.1 × 10⁻³") == expected
    assert m.parse_number(pair, "0.1") is None
    assert m.parse_number("(2.6 ± 0.1 × 10⁻³") is None
    assert m.parse_number("2.6 × 103") is None
    assert m.parse_number("2.6", "0.1 × 10^999") is None
    assert not inspect(cell=pair, value=0.0026, error="0.0001")
    assert inspect(cell=pair, value=0.0026, error="0.1")
    assert inspect(cell="(2.6 ± 0.1 × 10⁻³", value=0.0026, error="0.0001")
    prose = "Length was " + pair + " mm."
    match, = m._observed(prose, *expected)
    assert m._follows(match, "mm")
    assert not list(m._observed(prose, "2.6", "0.1"))
    assert not list(m._observed(prose.replace(")", ""), *expected))
    assert not list(m._observed(prose.replace("⁻³", "3"), "2.6", "0.1"))


def test_numeric_and_ownership_edge_cases():
    assert m.parse_number("24 ± 5", "7") is None
    assert m.parse_number("24", "−2") is None
    assert m.parse_number("24 ± 5", "5.0") == ("24", "5")
    scope, chunk = reading(cell="2.4 × 10⁻¹", value=0.24)
    scope["measurement"]["raw_value"] = "2.4 × 10⁻¹"
    anchor = provenance.locate_chunk(scope, chunk)
    assert not m.verify(scope, chunk, anchor)
    same = {"title": "Alpha", "aliases": [], "page_type": "material"}
    assert rr.direct(scope, anchor, [same]) == same
    assert not rr.direct(scope, anchor, [same, {**same, "page_type": "method"}])
    assert rr.source_problem({"scope":scope}, SimpleNamespace(metadata={"paper_doc_id":"doc",
        "paper_chunk":{"chunk_id": "other"}}))


def test_bookmark_tool_reuses_record_and_never_crosses_workspaces(archive):
    import asyncio
    from tcode_agent.tools.base import ToolContext
    from tcode_agent.tools.builtin.evidence_write import EvidenceWriteParameters, EvidenceWriteTool

    w, _, _, _, _ = archive
    work = str(w.workdir)
    def call(where, **kwargs):
        ctx = ToolContext("session","turn","build",None,extra={"workdir":where})
        return asyncio.run(EvidenceWriteTool().execute(kwargs, ctx))
    before = E.browse(workdir=work)["total"]
    assert call(str(w.workdir/"other"),bookmark_ids=["record-0"]).error
    assert call(work,bookmark_ids=["record-0"],content="another note").error
    assert call(work,bookmark_ids=["record-0","missing"]).error
    assert not E.saved_ids(["record-0"],workdir=work)
    saved=call(work,**EvidenceWriteParameters(bookmark_ids=["record-0","record-0"]).model_dump())
    assert not saved.error and saved.metadata["bookmarked"]==["record-0"]
    assert E.browse(workdir=work)["total"]==before
    assert E.saved_ids(["record-0"],workdir=work)==["record-0"]
