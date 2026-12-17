import asyncio
import importlib
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from plugins.paper_research_workflow.wiki import background
from plugins.paper_research_workflow.wiki.review import build_review_model, default_review_selection
from tcode_agent.server import wiki_api, wiki_review
from tcode_agent.server.paper_wiki_loader import paper_wiki_module


def test_model_background_requires_explicit_review():
    operations = [{"type": "upsert_page", "page": {"title": "Starch", "claims": [
        {"claim_id": "model", "statement": "Background", "origin": "model_background"},
        {"claim_id": "paper", "statement": "Observation", "origin": "paper_library"},
    ]}}]
    review = build_review_model(operations)
    changes = review["operations"][0]["claim_changes"]
    selected = default_review_selection(review)["operations"][0]["accepted_claim_change_ids"]
    assert selected == [changes[1]["change_id"]]


def test_uncited_background_is_reviewed_for_content_not_citation(tmp_path, monkeypatch):
    store = paper_wiki_module().PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    prepared = {"operations": [{"type": "upsert_page", "page": {
        "canonical_key": "method:catalog", "title": "Catalog", "page_type": "method",
    }}]}
    background.attach_background(prepared, [{"key": "method:catalog", "entries": [
        {"statement": "A catalog lists entries."}, {"statement": "Conflicting information."},
    ]}])
    p = store.stage_proposal(operations=prepared["operations"], trigger_kind="entity_background",
                             trigger_doc_ids=[], created_by="owner", require_evidence=False)
    a, b = wiki_review.inputs(store, p)
    pid = p["proposal_id"]
    old = {"hash": p["proposal_hash"], "job_id": "old", "items": {
        a: {"risk": "high", "source": "rule", "reason": "缺少可读取的有效原文证据"},
        b: {"risk": "high", "source": "rule", "reason": "原文主体待归属"}}}
    wiki_review.write(store, "review:" + pid, old)
    shown = wiki_review.state(store, pid, "owner")["review"]["items"]
    assert shown[a]["risk"] == "medium" and "模型补充" in shown[a]["reason"]
    assert shown[b]["risk"] == "high" and wiki_review.read(store, "review:" + pid) == old

    async def assess(_, batch):
        assert all(row["background"] and not row["source"] for row in batch)
        return [{"id": a, "risk": "low", "reason": "内容自洽"},
                {"id": b, "risk": "high", "reason": "与条目含义矛盾"}], {"model": "fixture", "tokens": 10}

    monkeypatch.setattr(wiki_review, "judge", assess)
    result = asyncio.run(wiki_review.run(store, p, store.create_job(job_type="wiki_review")["job_id"], "owner"))
    assert result["items"][a]["risk"] == "medium" and "模型补充" in result["items"][a]["reason"]
    assert result["items"][b]["risk"] == "high" and "矛盾" in result["items"][b]["reason"]
    assert not wiki_review.apply_low(store, p, result, {}, "owner", explicit=True)
    claims = p["review_model"]["operations"][0]["claim_changes"]
    claims[0]["after"]["evidence_ids"] = ["unreadable-record"]
    claims[1]["after"]["origin"] = "paper_library"
    assert all(reason == "缺少可读取的有效原文证据" for _, reason, _ in wiki_review.inputs(store, p).values())


def test_attach_background_appends_reviewable_common_knowledge():
    prepared = {
        "operations": [
            {"type": "upsert_page", "page": {
                "canonical_key": "substrate:example:starch", "title": "starch",
                "page_type": "compound", "claims": [],
            }},
            {"type": "upsert_page", "page": {
                "canonical_key": "mutation:example", "title": "H334N",
                "page_type": "mutation", "claims": [],
            }},
        ],
    }
    results = [
        {"key": "substrate:example:starch", "entries": [
            {"statement": "淀粉是由葡萄糖单元组成的多糖。", "fields": {"类别": "多糖"}, "confidence": "high"},
            {"statement": "", "fields": {}, "confidence": "high"},
        ]},
        {"key": "missing-key", "entries": [{"statement": "ignored", "fields": {}, "confidence": "high"}]},
    ]
    warnings = background.attach_background(prepared, results)
    starch_claims = prepared["operations"][0]["page"]["claims"]
    assert len(starch_claims) == 1
    claim = starch_claims[0]
    assert claim["origin"] == background.ORIGIN
    assert claim["evidence_ids"] == []
    assert claim["support_status"] == "manual_unverified"
    assert claim["scope"]["source_kind"] == "model_knowledge"
    assert claim["scope"]["entity_section"] == background.SECTION
    assert claim["scope"]["profile_fields"] == {"类别": "多糖"}
    assert "基础知识" in warnings[0]
    assert prepared["operations"][1]["page"]["claims"] == []


def test_background_endpoint_stages_only_the_requested_entity(tmp_path, monkeypatch):
    module = paper_wiki_module()
    wiki = module.PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    page = wiki.save_page({"page_type": "compound", "title": "Sample",
                           "summary": "Original summary", "content": "Original text"}, actor="tester")
    other = wiki.save_page({"page_type": "compound", "title": "Other"}, actor="tester")

    calls = []

    async def fake_background(workdir, items, *, strict):
        calls.append(items)
        assert strict and [item["key"] for item in items] == [page["canonical_key"]]
        return [{"key": page["canonical_key"], "entries": [
            {"statement": "General background.", "fields": {}, "confidence": "high"},
        ]}]

    monkeypatch.setattr(wiki_api, "_paper_wiki_store_for_request", lambda *_: (wiki, SimpleNamespace(user_id="tester")))
    monkeypatch.setattr(importlib.import_module(module.__name__ + ".background"), "generate_background", fake_background)
    app = FastAPI()
    app.include_router(wiki_api.router)
    client = TestClient(app)
    endpoint = f"/api/paper-wiki/pages/{page['page_id']}/background"
    response = client.post(endpoint)
    assert response.status_code == 200, response.text
    proposal = wiki.get_proposal(response.json()["proposal_id"])
    assert proposal["status"] == "pending_review"
    operation, = proposal["operations"]
    assert operation["page"]["page_id"] == page["page_id"]
    assert operation["page"]["content"] == "Original text"
    assert operation["page"]["summary"] == "Original summary"
    claim, = operation["page"]["claims"]
    assert claim["scope"]["source_kind"] == "model_knowledge"
    assert claim["support_status"] == "manual_unverified"
    assert default_review_selection(proposal["review_model"])["operations"][0]["accepted_claim_change_ids"] == []
    assert not wiki.get_page(page["page_id"])["claims"]
    assert not wiki.get_page(other["page_id"])["claims"]
    pending, = wiki.pending_changes_for_page(page)
    assert pending == {"proposal_id": proposal["proposal_id"], "record_count": 1, "background_count": 1}
    assert client.post(endpoint).json() == {**pending, "existing": True}
    assert len(calls) == 1
    assert not wiki.pending_changes_for_page(other)

    wiki.reject_proposal(proposal["proposal_id"], actor="tester", reason="Try again")
    assert not wiki.pending_changes_for_page(page)
    new = wiki.get_proposal(client.post(endpoint).json()["proposal_id"])
    assert new["proposal_id"] != proposal["proposal_id"] and len(calls) == 2
    selection = default_review_selection(new["review_model"])
    change, = new["review_model"]["operations"][0]["claim_changes"]
    selection["operations"][0]["accepted_claim_change_ids"] = [change["change_id"]]
    wiki.approve_and_apply_proposal(
        new["proposal_id"], actor="tester", expected_hash=new["proposal_hash"], selection=selection,
    )
    published = wiki.get_page(page["page_id"])
    assert len(published["claims"]) == 1
    assert client.post(endpoint).status_code == 409
    assert client.post(endpoint, params={"confirmed_revision": page["revision"]}).status_code == 409
    assert len(calls) == 2
    # A non-background suggestion carrying the existing knowledge must not block a retry.
    wiki.stage_proposal(
        operations=[{"type": "upsert_page", "page": {**published, "claims": [
            *published["claims"], {"statement": "Unrelated note."},
        ]}}], trigger_kind="manual", trigger_doc_ids=[], created_by="tester", require_evidence=False,
    )
    regular, = wiki.pending_changes_for_page(published)
    assert "background_count" not in regular
    assert client.post(endpoint, params={"confirmed_revision": published["revision"]}).json() == {"proposal_id": None}
    assert len(calls) == 3
    assert wiki.get_page(page["page_id"])["claims"] == published["claims"]


def test_background_concurrent_windows_reuse_one_proposal(tmp_path, monkeypatch):
    module = paper_wiki_module()
    store = module.PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    page = store.save_page({"page_type": "reading", "title": "Example"}, actor="tester")
    monkeypatch.setattr(wiki_api, "_paper_wiki_store_for_request", lambda *_: (store, SimpleNamespace(user_id="tester")))

    async def two_windows():
        entered, release = asyncio.Event(), asyncio.Event()

        async def generate(workdir, items, *, strict):
            entered.set()
            await release.wait()
            return [{"key": items[0]["key"], "entries": [
                {"statement": "A new detail.", "fields": {}, "confidence": "high"},
            ]}]

        monkeypatch.setattr(importlib.import_module(module.__name__ + ".background"), "generate_background", generate)
        first = asyncio.create_task(wiki_api.generate_page_background(page["page_id"], request=None))
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            with pytest.raises(HTTPException) as busy:
                await asyncio.wait_for(wiki_api.generate_page_background(page["page_id"], request=None), timeout=3)
            assert busy.value.status_code == 409 and "正在生成" in busy.value.detail
        finally:
            release.set()
        result = await first
        repeated = await wiki_api.generate_page_background(page["page_id"], request=None)
        assert repeated["existing"] and repeated["proposal_id"] == result["proposal_id"]
        return result["proposal_id"]

    proposal_id = asyncio.run(two_windows())
    # A second worker may already have called its model before the first INSERT.
    other = module.PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    operations = other.get_proposal(proposal_id)["operations"]
    operations[0]["page"]["claims"][0]["statement"] = "A different response."
    late = other.stage_proposal(
        operations=operations, trigger_kind="entity_background", trigger_doc_ids=[],
        created_by="tester", require_evidence=False,
    )
    assert late["proposal_id"] == proposal_id
    assert late["operations"][0]["page"]["claims"][0]["statement"] == "A new detail."
    assert len(store.pending_changes_for_page(page)) == 1


def test_background_toggle_persists_per_workspace(tmp_path, monkeypatch):
    module = paper_wiki_module()
    wiki = module.PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    assert wiki.entity_background_enabled() is False
    wiki.set_entity_background_enabled(True, actor="tester")
    reopened = module.PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    assert reopened.entity_background_enabled() is True

    monkeypatch.setattr(
        wiki_api, "_paper_wiki_store_for_request",
        lambda *_: (wiki, SimpleNamespace(user_id="tester", tenant_id="t", workspace_id="w")),
    )
    app = FastAPI()
    app.include_router(wiki_api.router)
    client = TestClient(app)
    assert client.get("/api/paper-wiki/entity-types/background").json() == {"enabled": True}
    response = client.put("/api/paper-wiki/entity-types/background", json={"enabled": False})
    assert response.status_code == 200
    assert response.json() == {"enabled": False}
    assert wiki.entity_background_enabled() is False
