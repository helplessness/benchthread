import hashlib
import io
from types import SimpleNamespace

import pytest
from openpyxl import load_workbook

from tcode_agent.server import wiki_extraction
from tcode_agent.server.paper_wiki_loader import paper_wiki_module


def _evidence(page=3, locator="Table 1", quote="kcat 1.5"):
    return [{"page": page, "locator": locator, "quote": quote}]


@pytest.fixture
def extraction_fixture(tmp_path, monkeypatch):
    store = paper_wiki_module().PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"source bytes for the extraction boundary test")
    document = {"doc_id": "paper-test", "pdf_path": str(pdf), "metadata": {"page_count": 3}}
    library = SimpleNamespace(ingest_pdf=lambda *args, **kwargs: {"record": document})
    monkeypatch.setattr(
        wiki_extraction, "paper_library_module",
        lambda: SimpleNamespace(PaperLibraryStore=lambda **kw: library),
    )
    payload = {
        "schema": "tcode.paper-extraction/v1",
        "source": {
            "title": "Synthetic fixture",
            "sha256": hashlib.sha256(pdf.read_bytes()).hexdigest(),
            "doi": "10.0000/example",
            "authors": ["Example A"],
            "journal": "Example Journal",
            "year": 2026,
        },
        "paper": {
            "summary": "A synthetic study of TestP.",
            "sections": [{
                "title": "研究发现", "statement": "The study reports a TestP variant.",
                "fields": {"key": "value"}, "evidence": _evidence(),
            }],
        },
        "entities": [
            {
                "kind": "protein", "id": "P", "name": "TestP",
                "canonical_key": "protein:example:testp",
                "aliases": ["Test enzyme"],
                "sections": [{
                    "title": "名称、分类与结构特征",
                    "statement": "Test enzyme",
                    "fields": {"species": "Example species", "gene": "TestP"},
                    "evidence": _evidence(),
                }],
            },
            {
                "kind": "mutation", "id": "V", "name": "H334N", "parent": "P",
                "canonical_key": "mutation:example:testp:h334n",
                "reference": "Test reference",
                "sections": [{
                    "title": "变体身份与编号", "statement": "H334N",
                    "fields": {"mutation": "H334N"}, "evidence": _evidence(),
                }],
            },
        ],
        "records": [
            {
                "kind": "construct", "id": "C", "entity": "V",
                "fields": {"host": "E. coli", "vector": "pTEST"},
                "evidence": _evidence(),
            },
            {
                "kind": "assay", "id": "A", "entity": "V", "construct": "C",
                "fields": {"reaction": "phosphorolysis", "ph": 7, "temperature": 30},
                "evidence": _evidence(),
            },
            {
                "kind": "measurement", "id": "M1", "assay": "A", "entity": "V",
                "metrics": [{"name": "kcat", "value": 1.5, "unit": "s^-1"}],
                "fields": {"error": 0.1},
                "evidence": _evidence(),
            },
            {
                "kind": "measurement", "id": "M2", "assay": "A", "entity": "V",
                "metrics": [{"name": "Km", "value": 1.0, "unit": "mM"}],
                "fields": {},
                "evidence": _evidence(),
            },
            {
                "kind": "inhibition", "id": "I", "entity": "V",
                "fields": {"type": "mixed"}, "evidence": _evidence(),
            },
        ],
    }
    return store, pdf, payload


def _select(proposal, include):
    return {"operations": [{
        "operation_index": op["operation_index"],
        "include_operation": True,
        "include_page_fields": True,
        "accepted_claim_change_ids": [
            change["change_id"] for change in op["claim_changes"]
            if include(change["after"] or {})
        ],
    } for op in proposal["review_model"]["operations"]]}


def test_public_example_round_trip(tmp_path, monkeypatch):
    import json
    from scripts.tests.wiki_reader_sources import extraction_example

    monkeypatch.setenv("TCODE_EVIDENCE_SEMANTIC_SEARCH", "0")
    monkeypatch.setenv("TCODE_EVIDENCE_BACKGROUND_INDEX", "0")
    pdf, data = extraction_example(tmp_path / "example")
    store = paper_wiki_module().PaperWikiStore(
        library_root=tmp_path / "library", workdir=str(tmp_path), vector_search_enabled=False,
    )
    prepared = wiki_extraction.prepare_extraction(store, pdf, json.loads(data.read_text()), actor="tester")
    proposal = store.get_proposal(wiki_extraction.stage_extraction(store, prepared)["proposal_id"])
    assert proposal["status"] == "pending_review"
    result = store.approve_and_apply_proposal(
        proposal["proposal_id"], actor="tester", expected_hash=proposal["proposal_hash"],
        selection=_select(proposal, lambda _: True),
    )
    pages = {page["title"]: page for page in map(store.get_page, result["applied_page_ids"])}
    row, = store.paper_measurements(pages["Alpha"])
    assert [m["value"] for m in row["scope"]["metrics"]] == [24, 36]
    assert "Alpha 24 36" in store.evidence_records(row["evidence_ids"])[0]["content"]


def test_measurements_endpoint_includes_published_aligned_compiler_facts(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from tcode_agent.server import wiki_api

    store = paper_wiki_module().PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    page = store.save_page({"title": "TestP H334N", "page_type": "mutation", "claims": [
        {"claim_id": "aligned", "statement": "kcat: 1.5 s^-1", "evidence_ids": ["source"],
         "scope": {"fact_type": "kinetic_metric", "fact_label": "kcat", "table_alignment_status": "aligned", "page": 3}},
        {"claim_id": "ambiguous", "statement": "ambiguous value", "evidence_ids": ["source"],
         "scope": {"fact_type": "kinetic_metric", "table_alignment_status": "ambiguous"}},
    ]}, actor="tester")
    monkeypatch.setattr(wiki_api, "_paper_wiki_access_for_request", lambda *args, **kwargs: SimpleNamespace(store=store, scope=None))
    app = FastAPI()
    app.include_router(wiki_api.router)
    response = TestClient(app).get(f"/api/paper-wiki/pages/{page['page_id']}/measurements")
    assert response.status_code == 200
    claims = response.json()["measurements"]
    assert [claim["claim_id"] for claim in claims] == ["aligned"]
    with io.BytesIO(wiki_extraction.export_measurements(claims).getvalue()) as data:
        workbook = load_workbook(data, read_only=True)
        assert list(workbook["measurements"].values)[1][3:5] == ("kcat", "kcat: 1.5 s^-1")
        workbook.close()


def test_extraction_review_retry_and_export(extraction_fixture):
    store, pdf, payload = extraction_fixture

    def stage():
        prepared = wiki_extraction.prepare_extraction(store, pdf, payload, actor="tester")
        return store.get_proposal(wiki_extraction.stage_extraction(store, prepared)["proposal_id"])

    first = stage()
    assert first["trigger_kind"] == "paper_extraction"
    assert store.list_pages()["total"] == 0
    assert {op["page"]["page_type"] for op in first["operations"]} == {"paper", "protein", "mutation"}

    with pytest.raises(paper_wiki_module().WikiValidationError, match="明确选择"):
        store.approve_and_apply_proposal(first["proposal_id"], actor="tester", expected_hash=first["proposal_hash"])

    store.approve_and_apply_proposal(
        first["proposal_id"], actor="tester", expected_hash=first["proposal_hash"],
        selection=_select(first, lambda claim: not claim["statement"].startswith("M2")),
    )
    pages = {item["page_type"]: item for item in store.list_pages()["pages"]}
    assert pages["mutation"]["title"].endswith("H334N")
    rows = store.paper_measurements(pages["protein"])
    assert [row["scope"]["measurement"]["id"] for row in rows] == ["M1"]
    assert rows[0]["scope"]["metrics"] == [{"metric": "kcat", "value": 1.5, "unit": "s^-1"}]
    assert not store.paper_measurements(pages["protein"], allowed_page_ids=[pages["protein"]["page_id"]])

    exported = load_workbook(wiki_extraction.export_measurements(rows), read_only=True)
    sheet = exported["measurements"]
    values = list(sheet.values)
    assert values[0][:3] == ("来源文档\nsource_doc_id", "测量 ID\nmeasurement_id", "实体\nentity")
    assert values[1][:6] == ("paper-test", "M1", "TestP H334N", "kcat", 1.5, "s^-1")
    exported.close()

    resumed = stage()
    assert resumed["proposal_id"] != first["proposal_id"]
    assert len(resumed["operations"]) == 1
    assert stage()["proposal_id"] == resumed["proposal_id"]
    store.approve_and_apply_proposal(
        resumed["proposal_id"], actor="tester", expected_hash=resumed["proposal_hash"],
        selection=_select(resumed, lambda claim: True),
    )
    assert stage()["status"] == "applied"
    assert len(store.paper_measurements(pages["protein"])) == 2
    assert store.get_page(pages["protein"]["page_id"])["source_doc_ids"] == ["paper-test"]


def test_extraction_rejects_wrong_source_and_bad_parent(extraction_fixture):
    store, pdf, payload = extraction_fixture
    payload["source"]["sha256"] = "wrong"
    with pytest.raises(ValueError, match="sha256"):
        wiki_extraction.prepare_extraction(store, pdf, payload, actor="tester")
    payload["source"]["sha256"] = hashlib.sha256(pdf.read_bytes()).hexdigest()
    payload["entities"][1]["parent"] = "missing"
    with pytest.raises(ValueError, match="parent"):
        wiki_extraction.prepare_extraction(store, pdf, payload, actor="tester")
    payload["entities"][1]["parent"] = "P"
    payload["schema"] = "other/schema"
    with pytest.raises(ValueError, match="tcode.paper-extraction/v1"):
        wiki_extraction.prepare_extraction(store, pdf, payload, actor="tester")


def test_import_uses_the_same_accession_key_as_rule_extraction():
    from plugins.paper_research_workflow.wiki.identity import entity_key

    first = wiki_extraction._canonical_key("", "protein", "First alias", "paper-a", identifier="uniprot:P12345")
    second = wiki_extraction._canonical_key("", "protein", "Second alias", "paper-b", identifier="uniprot:p12345")
    assert first == second == entity_key("protein", "Third alias", doc_id="paper-c", identifier="UNIPROT:P12345")


def test_repair_recreates_only_the_original_evidence_id(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from tcode_agent.evidence.store import EvidenceStore, build_evidence_record
    from tcode_agent.server import wiki_api

    store = wiki_api.paper_wiki_module().PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    store.save_page({"title": "Paper", "claims": [{
        "claim_id": "repair-me", "statement": "See the cited passage.", "evidence_ids": ["ev-original"],
        "scope": {"source_doc_id": "paper-one", "source_chunk_id": "chunk-one"},
    }]}, actor="tester")
    monkeypatch.setattr(wiki_api, "_paper_wiki_store_for_request", lambda *args: (store, None))

    def restore(doc_id, *, chunk_ids, fact_ids):
        assert (doc_id, chunk_ids, fact_ids) == ("paper-one", ["chunk-one"], [])
        EvidenceStore.add(build_evidence_record(
            evidence_id="ev-original", content="The cited passage.", defer_embedding=True,
        ), workdir=str(tmp_path))

    monkeypatch.setattr(wiki_api, "paper_library_module", lambda: SimpleNamespace(
        PaperLibraryStore=lambda **kwargs: SimpleNamespace(ensure_evidence_for_references=restore),
    ))
    app = FastAPI()
    app.include_router(wiki_api.router)
    response = TestClient(app).post("/api/paper-wiki/claims/repair-me/repair-evidence", json={})
    assert response.status_code == 200, response.text
    assert response.json()["evidence_state"] == "complete"


def test_extraction_combines_sources_for_one_entity(extraction_fixture, monkeypatch):
    store, pdf, payload = extraction_fixture
    document = {"doc_id": "paper-one", "pdf_path": str(pdf), "metadata": {"page_count": 3}}
    library = SimpleNamespace(ingest_pdf=lambda *args, **kwargs: {"record": document})
    monkeypatch.setattr(
        wiki_extraction, "paper_library_module",
        lambda: SimpleNamespace(PaperLibraryStore=lambda **kw: library),
    )

    def apply(doc_id):
        document["doc_id"] = doc_id
        payload["source"]["title"] = doc_id
        payload["source"]["sha256"] = hashlib.sha256(pdf.read_bytes()).hexdigest()
        prepared = wiki_extraction.prepare_extraction(store, pdf, payload, actor="tester")
        proposal = store.get_proposal(wiki_extraction.stage_extraction(store, prepared)["proposal_id"])
        store.approve_and_apply_proposal(
            proposal["proposal_id"], actor="tester", expected_hash=proposal["proposal_hash"],
            selection=_select(proposal, lambda claim: True),
        )

    apply("paper-one")
    apply("paper-two")
    pages = store.list_pages()["pages"]
    assert len([page for page in pages if page["page_type"] == "mutation"]) == 1
    variant = next(page for page in pages if page["page_type"] == "mutation")
    assert set(variant["source_doc_ids"]) == {"paper-one", "paper-two"}
    assert {row["scope"]["source_doc_id"] for row in store.paper_measurements(variant)} == {
        "paper-one", "paper-two",
    }
