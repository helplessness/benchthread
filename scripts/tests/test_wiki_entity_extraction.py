import asyncio
import json
from types import SimpleNamespace

import pytest

from plugins.paper_research_workflow.wiki import PaperWikiCompiler, PaperWikiStore, WikiConflictError
from plugins.paper_research_workflow.wiki import entity_extraction
from plugins.paper_research_workflow.wiki.entity_extraction import _extract_measurements as real_measurements
from tcode_agent.evidence.store import EvidenceStore, build_evidence_record
from tcode_agent.server import wiki_api


@pytest.fixture(autouse=True)
def no_measurement_model(monkeypatch):
    async def fake_measurements(*args, **kwargs):
        return []

    monkeypatch.setattr(entity_extraction, "_extract_measurements", fake_measurements)


def test_wiki_embedding_fallback_budget(monkeypatch):
    from tcode_agent.memory import embedding_provider as provider
    cls = provider.EmbeddingProvider
    monkeypatch.setattr(cls, "get_config", lambda _: {"provider": "ollama", "model": "fixture"})
    monkeypatch.setattr(provider, "_post_json", lambda *args, **kwargs: {})
    calls = []
    monkeypatch.setattr(cls, "_embed_ollama", lambda text, cfg: calls.append(text) or [1.0])
    token = provider.batch_fallback_budget.set(0)
    try:
        with pytest.raises(TimeoutError):
            cls.embed_many(["one", "two"])
        assert not calls
    finally:
        provider.batch_fallback_budget.reset(token)
    assert cls.embed_many(["one"]) == [[1.0]]


def test_merge_preserves_history_and_retargets_links(tmp_path):
    store = PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    def make(title, **fields):
        return store.save_page({"title": title, "page_type": "method", **fields}, actor="tester")
    a = make("Long name", aliases=["ABC"])
    b = make("ABC", claims=[{"statement": "Source statement", "evidence_ids": ["ev1"]}])
    ref = make("Reference", content=f"[ABC](wiki:{b['page_id']})")
    assert store.duplicate_entities(a)[0]["page_id"] == b["page_id"]
    revisions = {p["page_id"]: p["revision"] for p in (a,b)}
    with pytest.raises(WikiConflictError):
        store.merge_entities(*revisions, actor="tester", revisions=revisions, shared=lambda p: p["title"]=="Reference")
    assert store.get_page(b["page_id"])["status"] != "archived"
    store.merge_entities(*revisions, actor="tester", revisions=revisions, shared=lambda p: False)
    assert store.get_page(a["page_id"])["claims"][0]["evidence_ids"] == ["ev1"]
    assert store.get_page(b["page_id"])["status"] == "archived"
    assert a["page_id"] in store.get_page(ref["page_id"])["content"]


def test_cancel_cannot_be_overwritten_by_worker(tmp_path):
    store = PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    job_id = store.create_job(job_type="compile_document")["job_id"]
    store.cancel_compile(job_id)
    assert store.update_job(job_id, status="running", progress=.5)["status"] == "cancelled"


def test_ambiguous_owners_and_cross_type_review():
    owners = {("a", "term"): {"1", "2"}, ("b", "term"): {"3"}}
    resolve = entity_extraction._measurement_target
    assert resolve(owners, "a", "Term") == ("a", "")
    assert resolve(owners, "c", "Term") == ("c", "")
    assert resolve(owners, "b", "Term") == ("b", "3")
    ops = [{"page": {"page_type": k, "title": "Term", "canonical_key": k}} for k in ("a", "b")]
    warnings = entity_extraction.add_entity_findings(ops, ([], [], []))
    assert "跨类型同名" in warnings[0] and len(ops) == 2


def test_recheck_only_missing_mentions():
    text = "Sample A was compared with reference B."
    other = "A second observation of Sample A."
    gaps = entity_extraction._coverage_gaps([(1, {"S1": ("a", text), "S2": ("b", other)},
        [{"name": "Sample A", "source": "S1", "quote": text}], None)])
    assert gaps == [(("b", other), ["sample a"])]


@pytest.mark.parametrize("recover", [True, False])
def test_single_piece_followup_retry(tmp_path, monkeypatch, recover):
    wiki = PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    chunk = {"chunk_id": "source", "text": "A sample observation. " * 25, "page": 1}
    library = SimpleNamespace(get_record=lambda *a, **kw: {"l2_chunks": [chunk]})
    calls, messages = [], []

    async def extract(*args, focus=None):
        if focus is not None:
            calls.append(focus)
            if len(calls) == 1 or not recover:
                raise ValueError("malformed response")
        return []

    async def report(fraction, message):
        messages.append(message)

    monkeypatch.setattr(entity_extraction, "_extract", extract)
    _, _, warnings = asyncio.run(entity_extraction.extract_entity_operations(wiki, library, "source", progress=report))
    assert len(calls) == 2
    assert any("补查部分完成" in w for w in warnings) == (not recover)
    assert any("不完整" in m for m in messages) == (not recover)


def test_structured_table_measurement_survives_without_entity_match(tmp_path, monkeypatch):
    store = PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    store.save_entity_extraction("protein", {
        "enabled": True, "description": "Extract identified proteins", "fields": [],
    }, actor="tester")
    text = "| Object | Result (u) |\n| Sample X | 5 |"
    chunk = {"chunk_id": "source:table:1", "kind": "table_chunk", "table_id": "1", "page": 3, "text": text}
    library = SimpleNamespace(
        get_record=lambda *args, **kwargs: {"l2_chunks": [chunk]},
        ensure_evidence_for_references=lambda *args, **kwargs: {"chunk_evidence_ids": {chunk["chunk_id"]: "ev-table"}},
    )

    async def empty_entities(*args, **kwargs):
        return []

    async def measurements(workdir, rules, pieces, *, table_mode):
        assert table_mode and pieces == {"S1": text}
        row = {"source": "S1", "type_id": "protein", "entity": "Sample X", "metric": "Result",
               "value": "5", "unit": "u", "quote": "| Sample X | 5 |"}
        return [row, dict(row, value="(5 ± 1 × 10⁻³"), dict(row, quote="Not in the table")]

    monkeypatch.setattr(entity_extraction, "_extract", empty_entities)
    monkeypatch.setattr(entity_extraction, "_extract_measurements", measurements)
    operations, claims, warnings = asyncio.run(entity_extraction.extract_entity_operations(store, library, "source"))
    assert not operations and len(claims) == 1
    assert claims[0]["scope"]["attribution_pending"]
    assert claims[0]["scope"]["provenance"][0]["page"] == 3
    assert any("待归属" in warning for warning in warnings)
    assert "2 条测量未暂存：数值或误差格式不明 1 条、引句与原文不符 1 条。" in warnings


def test_default_compound_rule_respects_workspace_opt_out(tmp_path):
    wiki = PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    rules = lambda: entity_extraction._normalize_rules(wiki.list_entity_types()["types"])
    assert "compound" in rules()
    wiki.save_entity_extraction("compound", {"enabled": False}, actor="tester")
    assert "compound" not in rules()


def test_ambiguous_table_is_not_sent_for_measurement_extraction():
    chunk = {"chunk_id": "table-1", "kind": "table_chunk", "page": 4,
             "table_alignment_status": "ambiguous", "text": "| Sample | Activity |\n| A | 4 mg |"}
    assert entity_extraction._measurement_batches({"l2_chunks": [chunk]}) == ([], False)


def test_aligned_table_wins_over_flattened_numbers_but_not_surrounding_prose():
    text = "Mass is 9 kg. Speed (m/s) 1 +− 21 0 +− 3 15 +− 1 Temperature is 24 °C."
    table = "| Sample | A | B | C |\n| --- | --- | --- | --- |\n| Speed (m/s) | 1 ± 2 | 10 ± 3 | 15 ± 1 |"
    chunk = {"chunk_id": "page", "text": text, "page": 1}
    original = {"chunk_id": "table", "table_id": "tab", "table_alignment_status": "aligned",
                "text": table, "page": 1}
    batches, truncated = entity_extraction._measurement_batches({"l2_chunks": [chunk, original]})
    assert not truncated
    assert [v for mode, batch in batches if mode == "table" for v in batch.values()] == [("table", table)]
    assert [v for mode, batch in batches if mode == "text" for v in batch.values()] == [
        ("page", "Mass is 9 kg."), ("page", "Temperature is 24 °C.")]
    assert chunk["text"] == text
    assert list(entity_extraction._extraction_chunks([chunk, {**original, "page": 2}]))[0] == chunk
    assert list(entity_extraction._extraction_chunks([chunk])) == [chunk]


def test_references_excluded_without_discarding_conclusion_or_appendix():
    parts = ["Our conclusion. REFERENCES 1. Doe (2005)", "Two (2010) Three (2012)",
             "Appendix: More data (1999) (2000)"]
    assert [c["text"] for c in entity_extraction._extraction_chunks(
        [{"text": part} for part in parts])] == ["Our conclusion.", parts[-1]]


def test_short_table_reference_is_local_and_does_not_prove_the_value(monkeypatch):
    from tcode_agent import agent, providers
    from plugins.paper_research_workflow.wiki import measurements, provenance

    source = "| Object | Weight (kg) |\n| --- | --- |\n| Sample X | 12 |"

    class Model:
        def __init__(self, **kwargs):
            pass

        async def run(self, prompt, **kwargs):
            assert "[S1:R3] | Sample X | 12 |" in prompt
            return SimpleNamespace(content=json.dumps({"measurements": [
                {"source": "S1", "quote": "S1:R3", "value": "13"},
                {"source": "S2", "quote": "S1:R3", "value": "12"},
            ]}))

        async def close(self, **kwargs):
            pass

    monkeypatch.setattr(agent, "Agent", Model)
    monkeypatch.setattr(providers, "create_provider", lambda **kw: None)
    one, two = asyncio.run(real_measurements(".", {}, {"S1": source, "S2": "Other"}, True))
    assert one["quote"] == "| Sample X | 12 |" and two["quote"] == "S1:R3"
    chunk = {"table_id": "t", "table_alignment_status": "aligned", "text": source}
    scope = {"source_quote": one["quote"], "metrics": [{"metric": "Weight", "value": 13, "unit": "kg"}],
             "measurement": {"raw_value": one["value"]}}
    assert measurements.verify(scope, chunk, provenance.locate_chunk(scope, chunk))


def test_extraction_upload_uses_workspace_rule_results(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    module = wiki_api.paper_wiki_module()
    wiki = module.PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    wiki.save_entity_extraction("compound", {
        "enabled": True, "description": "论文测过的底物", "fields": [], "standalone": True,
    }, actor="tester")
    record = {"l2_chunks": [{"chunk_id": "c1", "text": "The reaction used starch as its substrate."}]}
    EvidenceStore.add(build_evidence_record(evidence_id="paper-starch", content=record["l2_chunks"][0]["text"], defer_embedding=True), workdir=str(tmp_path))
    library = SimpleNamespace(
        get_record=lambda *args, **kwargs: record,
        ensure_evidence_for_references=lambda *args, **kwargs: {"chunk_evidence_ids": {"c1": "paper-starch"}},
    )

    def fake_import(store, pdf_path, payload, *, actor):
        assert store is wiki and pdf_path.read_bytes() == b"source"
        return {
            "operations": [{"type": "upsert_page", "page": {"title": "Sample paper", "page_type": "paper", "claims": []}}],
            "trigger_kind": "paper_extraction", "trigger_doc_ids": ["doc-1"], "created_by": actor,
            "idempotency_key": "sample", "warnings": [],
        }

    def fake_stage(store, prepared):
        return store.stage_proposal(**prepared)

    async def fake_model(workdir, rules, pieces):
        assert "compound" in rules
        return [{"type_id": "compound", "source": "S1", "quote": pieces["S1"], "name": "starch", "statement": "文中以淀粉为底物。", "fields": []}]

    monkeypatch.setattr(wiki_api, "_paper_wiki_store_for_request", lambda *_: (wiki, SimpleNamespace(user_id="tester")))
    monkeypatch.setattr(wiki_api, "prepare_extraction", fake_import)
    monkeypatch.setattr(wiki_api, "stage_extraction", fake_stage)
    monkeypatch.setattr(wiki_api, "paper_library_module", lambda: SimpleNamespace(PaperLibraryStore=lambda **kwargs: library))
    monkeypatch.setattr(module.entity_extraction, "_extract", fake_model)
    app = FastAPI()
    app.include_router(wiki_api.router)
    response = TestClient(app).post("/api/paper-wiki/extractions/import", files={
        "extraction": ("sample.json", b"{}"), "pdf": ("sample.pdf", b"source"),
    })
    assert response.status_code == 200, response.text
    proposal = wiki.get_proposal(response.json()["proposal_id"])
    assert proposal["status"] == "pending_review"
    assert [op["page"]["page_type"] for op in proposal["operations"]] == ["paper", "compound"]
    assert proposal["operations"][1]["page"]["claims"][0]["evidence_ids"] == ["paper-starch"]


def test_typed_fields_and_relations_produce_generic_pages(tmp_path, monkeypatch):
    wiki = PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    rules = {
        "paper": {"fields": [{"name": "作者", "type": "text"}],
                  "relations": [{"predicate": "研究", "target_type": "protein"}]},
        "protein": {"fields": [{"name": "物种", "type": "text"}]},
        "mutation": {"fields": [{"name": "所属蛋白", "type": "text"},
                                {"name": "相对活性", "type": "number"}],
                     "relations": [{"predicate": "属于", "target_type": "protein"}]},
    }
    for type_id, rule in rules.items():
        wiki.save_entity_extraction(type_id, {
            "enabled": True, "standalone": True,
            "description": f"抽取 {type_id}", **rule,
        }, actor="tester")
    with pytest.raises(Exception, match="类型"):
        wiki.save_entity_extraction("protein", {
            "enabled": True, "description": "坏字段", "standalone": True,
            "fields": [{"name": "名称", "type": "json"}],
        }, actor="tester")
    passage = "Test paper studies CcStP and its H334N variant with high activity."
    record = {
        "metadata": {"title": "Test paper"},
        "l2_facts": [
            {"fact_id": "paper-demo:fact:1", "fact_type": "mutation", "label": "Mutation", "value": "H334N"},
        ],
        "l2_chunks": [{"chunk_id": "chunk-1", "text": passage}],
    }
    library = SimpleNamespace(
        get_record=lambda *args, **kwargs: record,
        ensure_evidence_for_references=lambda *args, **kwargs: {"chunk_evidence_ids": {"chunk-1": "paper-demo-evidence"}},
    )
    EvidenceStore.add(build_evidence_record(
        evidence_id="paper-demo-evidence", content=passage, source_type="paper",
        locator="PDF p. 1", artifact_refs={"doc_id": "paper-demo"}, defer_embedding=True,
    ), workdir=str(tmp_path))

    async def fake_model(workdir, rules, pieces):
        base = {"identifier": "", "source": "S1", "quote": passage, "summary": "研究 CcStP 及其 H334N 变体。",
                "statement": "论文研究 CcStP 的 H334N 变体。", "fields": [], "relations": []}
        return [
            {**base, "type_id": "paper", "name": "Test paper",
             "fields": [{"name": "作者", "value": "Smith"}],
             "relations": [{"predicate": "研究", "target_type": "protein",
                            "target_name": "CcStP", "target_identifier": ""}]},
            {**base, "type_id": "protein", "name": "CcStP",
             "fields": [{"name": "物种", "value": "Corynebacterium callunae"}]},
            {**base, "type_id": "mutation", "name": "CcStP H334N",
             "statement": "CcStP H334N 的相对活性为 1.5。",
             "fields": [{"name": "所属蛋白", "value": "CcStP"},
                        {"name": "相对活性", "value": "1.5"},
                        {"name": "单位", "value": "忽略"}]},
        ]

    monkeypatch.setattr(entity_extraction, "_extract", fake_model)
    proposal = asyncio.run(PaperWikiCompiler(wiki_store=wiki, library_store=library).compile_ingested_document("paper-demo"))
    pages = [operation["page"] for operation in proposal["operations"]]
    assert [page["page_type"] for page in pages].count("paper") == 1
    assert not any(page.get("title") == "Test paper" and page["page_type"] == "paper" and page.get("origin") == entity_extraction.ORIGIN for page in pages)
    mutation = next(page for page in pages if page["page_type"] == "mutation")
    assert mutation["canonical_key"].startswith("mutation:entity:")
    configured = [claim for claim in mutation["claims"] if claim["origin"] == entity_extraction.ORIGIN]
    assert any(claim["scope"]["profile_fields"].get("相对活性") == "1.5" for claim in configured)
    assert all("单位" not in claim["scope"].get("profile_fields", {}) for claim in configured)
    assert any(claim["scope"].get("schema") == entity_extraction.RELATION_SCHEMA for claim in configured)
    paper = next(page for page in pages if page["page_type"] == "paper")
    assert any(claim["scope"].get("entity_section") == "文献信息" for claim in paper["claims"])
    selection = {"operations": [
        {"operation_index": item["operation_index"], "include_operation": True, "include_page_fields": True,
         "accepted_claim_change_ids": [change["change_id"] for change in item["claim_changes"]]}
        for item in wiki.get_proposal(proposal["proposal_id"])["review_model"]["operations"]
    ]}
    applied = wiki.approve_and_apply_proposal(
        proposal["proposal_id"], actor="tester", expected_hash=proposal["proposal_hash"], selection=selection,
    )
    page_ids = {wiki.get_page(page_id)["page_type"]: page_id for page_id in applied["applied_page_ids"]}
    relations = wiki.page_relations(page_ids["mutation"])
    assert any(item["predicate"] == "属于" and item["title"] == "CcStP"
               and item["page_id"] == page_ids["protein"] for item in relations)
    assert any(item["predicate"] == "研究" for item in wiki.page_relations(page_ids["paper"]))


def test_workspace_rules_reach_compile_and_require_review(tmp_path, monkeypatch):
    wiki = PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    wiki.save_entity_type("test_reagent", "实验试剂", actor="tester")
    wiki.review_entity_type("test_reagent", "approved", actor="tester", expected_status="pending")
    rule = {"enabled": True, "standalone": True, "description": "论文实际使用的试剂", "fields": ["角色"]}
    wiki.save_entity_extraction("test_reagent", rule, actor="tester")
    wiki.save_entity_extraction("method", {**rule, "standalone": False}, actor="tester")
    EvidenceStore.add(build_evidence_record(evidence_id="paper-example", content="Reagent X was measured with method Y.", defer_embedding=True), workdir=str(tmp_path))
    record = {
        "metadata": {"title": "Test paper"},
        "l2_chunks": [{"chunk_id": "chunk-1", "text": "Reagent X was measured with method Y."}],
    }
    library = SimpleNamespace(
        get_record=lambda *args, **kwargs: record,
        ensure_evidence_for_references=lambda *args, **kwargs: {"chunk_evidence_ids": {"chunk-1": "paper-example"}},
    )

    async def fake_model(workdir, rules, pieces):
        assert workdir == tmp_path
        assert {"test_reagent", "method", "compound"} <= set(rules)
        assert rules["test_reagent"]["description"] == rule["description"]
        assert "Reagent X" in pieces["S1"]
        candidate = {
            "type_id": "test_reagent", "name": "Reagent X", "statement": "本论文报告测定了 Reagent X。",
            "source": "S1", "quote": "Reagent X was measured with method Y.",
            "fields": [{"name": "角色", "value": "被测对象"}, {"name": "额外字段", "value": "忽略"}],
        }
        return [
            candidate,
            {**candidate, "type_id": "method", "name": "method Y"},
            {**candidate, "name": "invented", "quote": "invented was measured"},
            {**candidate, "type_id": "not-configured"},
        ]

    monkeypatch.setattr(entity_extraction, "_extract", fake_model)
    proposal = asyncio.run(PaperWikiCompiler(wiki_store=wiki, library_store=library).compile_ingested_document(
        "paper-demo", auto_approve_new_pages=True,
    ))
    assert proposal["status"] == "pending_review"
    assert wiki.list_pages()["total"] == 0
    paper, reagent = [operation["page"] for operation in proposal["operations"]]
    assert paper["claims"][0]["scope"]["entity_name"] == "method Y"
    assert reagent["title"] == "Reagent X"
    assert reagent["claims"][0]["evidence_ids"] == ["paper-example"]
    assert "额外字段" not in reagent["claims"][0]["scope"]["profile_fields"]
    from tcode_agent.server.wiki_review import source_subset
    subset = source_subset(wiki,proposal,{"subset":"entity","operation_index":1,"hash":proposal["proposal_hash"]})
    assert subset["chunks"] == ["chunk-1"]
    extra = asyncio.run(PaperWikiCompiler(wiki_store=wiki,library_store=library).compile_ingested_document(
        "paper-demo", subset=subset, created_by="tester"))
    assert extra["parent_proposal_id"] == proposal["proposal_id"]
    assert extra["status"] == "pending_review"
    assert wiki.get_proposal(proposal["proposal_id"])["superseded_by"] == extra["proposal_id"]
    assert wiki.list_proposals(status="pending_review")["count"] == 1
    assert extra["review_model"]["change_count"] == proposal["review_model"]["change_count"]
    proposal = extra
    selection = {"operations": [
        {"operation_index": item["operation_index"], "include_operation": True, "include_page_fields": True,
         "accepted_claim_change_ids": [change["change_id"] for change in item["claim_changes"]]}
        for item in wiki.get_proposal(proposal["proposal_id"])["review_model"]["operations"]
    ]}
    wiki.save_entity_extraction("test_reagent", {**rule, "enabled": False}, actor="tester")
    with pytest.raises(WikiConflictError, match="停用"):
        wiki.approve_and_apply_proposal(proposal["proposal_id"], actor="tester", expected_hash=proposal["proposal_hash"], selection=selection)
    wiki.save_entity_extraction("test_reagent", rule, actor="tester")
    published = wiki.approve_and_apply_proposal(proposal["proposal_id"], actor="tester", expected_hash=proposal["proposal_hash"], selection=selection)
    assert published["status"] == "applied"
    assert wiki.list_pages()["total"] == 2


def test_aliases_merge_one_paper_entity_and_dedupe_paper_metadata(tmp_path, monkeypatch):
    wiki = PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    wiki.save_entity_extraction("protein", {
        "enabled": True, "standalone": True, "description": "蛋白",
        "fields": [{"name": "物种", "type": "text"}], "relations": [],
    }, actor="tester")
    wiki.save_entity_extraction("paper", {
        "enabled": True, "standalone": False, "description": "论文资料",
        "fields": [{"name": "作者", "type": "text"}, {"name": "期刊", "type": "text"}],
        "relations": [],
    }, actor="tester")
    first = "Test paper: CcStP (Corynebacterium callunae starch phosphorylase) is a starch phosphorylase."
    second = "Test paper: Corynebacterium callunae starch phosphorylase (CcStP) was studied."
    record = {"metadata": {"title": "Test paper"}, "l2_chunks": [
        {"chunk_id": "chunk-1", "text": first},
        {"chunk_id": "chunk-2", "text": second},
    ]}
    library = SimpleNamespace(
        get_record=lambda *args, **kwargs: record,
        ensure_evidence_for_references=lambda doc_id, chunk_ids: {
            "chunk_evidence_ids": {chunk_id: f"ev-{chunk_id}" for chunk_id in chunk_ids},
        },
    )

    async def fake_model(workdir, rules, pieces):
        common = {"identifier": "", "summary": "", "relations": []}
        return [
            {**common, "type_id": "protein", "name": "CcStP", "source": "S1", "quote": first,
             "statement": "CcStP 是淀粉磷酸化酶。", "aliases": ["Corynebacterium callunae starch phosphorylase"],
             "fields": [{"name": "物种", "value": "Corynebacterium callunae"}]},
            {**common, "type_id": "protein", "name": "Corynebacterium callunae starch phosphorylase",
             "source": "S2", "quote": second, "statement": "论文研究该蛋白。", "aliases": ["CcStP"],
             "fields": [{"name": "物种", "value": "Corynebacterium callunae"}]},
            {**common, "type_id": "paper", "name": "Test paper", "source": "S1", "quote": first,
             "statement": "作者为 Smith。", "aliases": [],
             "fields": [{"name": "作者", "value": "Smith"}]},
            {**common, "type_id": "paper", "name": "Test paper", "source": "S2", "quote": second,
             "statement": "作者为 Smith。", "aliases": [],
             "fields": [{"name": "期刊", "value": "Biochem. J."}]},
        ]

    monkeypatch.setattr(entity_extraction, "_extract", fake_model)
    pages, claims, warnings = asyncio.run(entity_extraction.extract_entity_operations(
        wiki, library, "paper-demo",
    ))
    assert warnings == []
    page = pages[0]["page"]
    assert page["title"] == "Corynebacterium callunae starch phosphorylase"
    assert page["aliases"] == ["CcStP"]
    assert sum(1 for item in page["claims"] if item["scope"].get("schema") != entity_extraction.RELATION_SCHEMA) == 2
    metadata = [claim for claim in claims if claim["scope"].get("entity_section") == "文献信息"]
    assert len(metadata) == 1
    assert metadata[0]["scope"]["profile_fields"] == {
        "对象": "Test paper", "作者": "Smith", "期刊": "Biochem. J.",
    }


def test_table_supplement_only_reuses_cited_identity_not_parent_claims(tmp_path, monkeypatch):
    wiki = PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    wiki.save_entity_extraction("protein", {"enabled": True, "standalone": True, "description": "protein",
                               "fields": [], "relations": []}, actor="tester")
    quote = "| Wild-type‡ | 7 |"
    table = {"kind": "table_chunk", "chunk_id": "chunk", "table_id": "T", "page": 1,
             "table_alignment_status": "aligned", "caption": "Pabc measurements", "footnotes": ["‡ At 10 K."],
             "text": "| Sample | Width (mm) |\n| --- | --- |\n" + quote}
    parent = {"status": "pending_review", "trigger_kind": "paper_ingest", "trigger_doc_ids": ["doc"],
              "operations": [{"page": {"title": "Parent Alpha", "page_type": "protein", "aliases": ["Pabc", "unused"],
                 "source_doc_ids": ["doc"], "canonical_key": "protein:parent",
                 "claims": [{"statement": "must not carry over", "evidence_ids": ["old"],
                    "scope": {"source_doc_id": "doc", "source_quote": "Parent Alpha (Pabc) is the sample."}}]}}]}
    monkeypatch.setattr(wiki, "get_proposal", lambda pid: parent)
    library = SimpleNamespace(get_record=lambda *a, **kw: {"l2_chunks": [table]},
                              ensure_evidence_for_references=lambda *a, **kw: {"chunk_evidence_ids": {"chunk": "new"}})

    async def extract(*args, **kwargs):
        return []

    async def measure(*args, **kwargs):
        return [{"source": "S1", "entity": "Wild-type‡", "metric": "Width", "value": "7", "unit": "mm",
                 "condition": "10 K", "quote": quote}]

    monkeypatch.setattr(entity_extraction, "_extract", extract)
    monkeypatch.setattr(entity_extraction, "_extract_measurements", measure)
    subset = {"chunks": [], "mode": "tables", "parent": "parent"}
    pages, rest, warnings = asyncio.run(entity_extraction.extract_entity_operations(wiki, library, "doc", subset=subset))
    assert not rest and not warnings and len(pages) == 1
    page = pages[0]["page"]
    assert page["canonical_key"] == "protein:parent" and len(page["claims"]) == 1
    claim = page["claims"][0]
    assert claim["evidence_ids"] == ["new"] and claim["scope"]["entity_name"] == "Wild-type‡"
    assert claim["scope"]["attribution_basis"] == "table_caption"
    assert not entity_extraction._table_identities(parent, "other", {})[1]
    table["caption"] = "unused measurements"
    pages, rest, _ = asyncio.run(entity_extraction.extract_entity_operations(wiki, library, "doc", subset=subset))
    assert not pages and rest[0]["scope"]["attribution_pending"]


def test_reference_sample_needs_an_unambiguous_table_and_parent():
    resolve = entity_extraction._table_reference_protein
    owners = {("protein", "pabc"): {"A"}, ("protein", "pxyz"): {"B"}}
    chunk = {"table_alignment_status": "aligned", "caption": "Pabc–ligand complexes"}
    loc = {"column_index": 2, "row": ["Wild-type‡", "7"], "header": "Length"}
    assert resolve(owners, "Wild-type", chunk, loc) == "A"
    assert resolve(owners, "WT", chunk, dict(loc, row=["Length", "7"], header="WT")) == "A"
    assert not resolve(owners, "WT", chunk, loc)
    assert not resolve(owners, "Wild-type", chunk, dict(loc, column_index=None))
    assert not resolve(owners, "Wild-type", chunk, dict(loc, header="Pxyz"))
    assert not resolve(owners, "Wild-type", dict(chunk, table_alignment_status="ambiguous"), loc)
    assert not resolve(owners, "Wild-type", dict(chunk, caption="Pabc and Pxyz"), loc)
    assert not resolve(owners, "Wild-type", dict(chunk, caption="Pabc2"), loc)
    assert not resolve({("protein", "pabc"): {"A", "B"}}, "Wild-type", chunk, loc)


def test_supplement_type_disagreement_requires_an_identical_cell_and_unique_name(tmp_path, monkeypatch):
    wiki = PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    for kind in ("protein", "mutation"):
        wiki.save_entity_extraction(kind, {"enabled": True, "standalone": True, "description": kind,
                                   "fields": [], "relations": []}, actor="tester")
    quote = "| Width (mm) | 7 |"
    table = {"kind": "table_chunk", "chunk_id": "chunk", "table_id": "T", "page": 1,
             "table_alignment_status": "aligned", "text": "| Test | A12K |\n| --- | --- |\n" + quote}
    anchor = {"precision": "cell", "table_id": "T", "row_index": 1, "column_index": 2, "header": "A12K", "cell": "7"}
    scope = {"schema": entity_extraction.MEASUREMENT_SCHEMA, "source_doc_id": "doc", "source_chunk_id": "chunk",
             "source_quote": "A12K is the sample.", "provenance": [anchor]}
    sample = {"title": "A12K", "page_type": "mutation", "source_doc_ids": ["doc"], "canonical_key": "mutation:alpha",
              "claims": [{"scope": scope, "evidence_ids": ["ev"]}]}
    parent = {"status": "pending_review", "trigger_kind": "paper_ingest", "trigger_doc_ids": ["doc"],
              "operations": [{"page": sample}]}
    monkeypatch.setattr(wiki, "get_proposal", lambda pid: parent)
    library = SimpleNamespace(get_record=lambda *a, **kw: {"l2_chunks": [table]},
                              ensure_evidence_for_references=lambda *a, **kw: {"chunk_evidence_ids": {"chunk": "ev"}})

    async def extract(*a, **kw):
        return []

    async def measure(*a, **kw):
        return [{"source": "S1", "entity": "A12K", "type_id": "protein", "metric": "Width",
                 "value": "7", "unit": "mm", "quote": quote}]

    monkeypatch.setattr(entity_extraction, "_extract", extract)
    monkeypatch.setattr(entity_extraction, "_extract_measurements", measure)

    def run():
        return asyncio.run(entity_extraction.extract_entity_operations(
            wiki, library, "doc", subset={"chunks": [], "mode": "tables", "parent": "parent"}))

    pages, rest, _ = run()
    assert not rest and pages[0]["page"]["page_type"] == "mutation"
    assert pages[0]["page"]["claims"][0]["scope"]["attribution_basis"] == "same_source_cell"
    anchor["cell"] = "8"
    assert run()[1][0]["scope"]["attribution_pending"]
    anchor["cell"] = "7"
    parent["operations"].append({"page": dict(sample, canonical_key="mutation:beta")})
    assert run()[1][0]["scope"]["attribution_pending"]


def test_measurement_extraction_attaches_kinetic_rows_to_entity(tmp_path, monkeypatch):
    wiki = PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    for kind in ("mutation", "protein"):
        wiki.save_entity_extraction(kind, {
            "enabled": True, "standalone": True, "description": kind,
            "fields": [], "relations": [],
        }, actor="tester")
    passage = "H334A mutant: Km starch 0.25 mM; kcat 0.52 s−1 at 30 °C, pH 7.0."
    record = {"metadata": {"title": "Test paper"}, "l2_chunks": [{"chunk_id": "chunk-1", "text": passage}]}
    library = SimpleNamespace(
        get_record=lambda *args, **kwargs: record,
        ensure_evidence_for_references=lambda doc_id, chunk_ids: {
            "chunk_evidence_ids": {chunk_id: f"ev-{chunk_id}" for chunk_id in chunk_ids},
        },
    )

    async def fake_model(workdir, rules, pieces):
        return [{
            "type_id": "mutation", "name": "H334A", "aliases": [], "identifier": "",
            "summary": "", "statement": "H334A 是突变体。", "source": "S1",
            "quote": passage, "fields": [], "relations": [],
        }]

    async def fake_measurements(workdir, rules, pieces, table_mode=False):
        common = {
            "type_id": "protein", "entity": "Example H334A", "unit": "mM",
            "participant": "starch", "condition": "phosphorolysis; 30 °C; pH 7.0",
            "error": "", "source": "S1", "quote": passage,
        }
        return [
            {**common, "metric": "Km", "value": "0.25"},
            {**common, "metric": "kcat", "value": "0.52", "unit": "s−1"},
        ]

    monkeypatch.setattr(entity_extraction, "_extract", fake_model)
    monkeypatch.setattr(entity_extraction, "_extract_measurements", fake_measurements)
    pages, _claims, warnings = asyncio.run(entity_extraction.extract_entity_operations(
        wiki, library, "paper-demo",
    ))
    assert warnings == []
    page = pages[0]["page"]
    measurements = [claim for claim in page["claims"]
                    if claim["scope"].get("schema") == entity_extraction.MEASUREMENT_SCHEMA]
    assert len(measurements) == 2
    assert {item["scope"]["metrics"][0]["metric"] for item in measurements} == {"Km", "kcat"}
    assert all(item["scope"]["entity"]["canonical_key"] == page["canonical_key"] for item in measurements)
    assert page["content"].count("Km") == 0


def test_claim_dedupe_collapses_paraphrases_and_keeps_numeric_findings():
    def claim(statement, fields, *, schema="", target="", origin=entity_extraction.ORIGIN):
        scope = {"entity_section": "变体", "profile_fields": fields}
        if schema:
            scope["schema"] = schema
        if target:
            scope.update({"predicate": "属于", "target_type": "protein", "target_canonical_key": target})
        return {"claim_id": statement[:12], "statement": statement, "origin": origin, "scope": scope,
                "evidence_ids": ["e1"]}

    claims = [
        claim("在 30 °C、pH 7.0 条件下,H334A 突变体的淀粉磷酸解催化效率与野生型相比未改变。",
              {"对象": "H334A", "所属蛋白": "CcStP", "效应": "未改变", "条件": "30 °C、pH 7.0"}),
        claim("H334A 突变体在 30 °C、pH 7.0 下磷酸解淀粉的催化效率与野生型相比没有变化。",
              {"对象": "H334A", "所属蛋白": "CcStP", "效应": "没有变化", "条件": "30 °C、pH 7.0"}),
        claim("论文研究了 CcStP 的 H334A 突变体。", {"对象": "H334A", "所属蛋白": "CcStP"}),
        claim("在突变体中,H334A 使 G1P 与游离酶的结合减弱约 50 倍。",
              {"对象": "H334A", "效应": "G1P 结合减弱", "数值": "50", "单位": "fold"}),
        claim("在 H334A 突变体中,磷酸饱和时 KdGL 相对无磷酸条件增大约 3 倍。",
              {"对象": "H334A", "效应": "KdGL 增大", "数值": "3", "单位": "fold"}),
        claim("资料显示,CcStP 的 R242A 突变体在二聚体界面附近发生了侧链替换。",
              {"对象": "R242A", "所属蛋白": "CcStP"}),
        claim("属于：CcStP", {}, schema=entity_extraction.RELATION_SCHEMA, target="protein:ccstp"),
        claim("属于：CcStP", {}, schema=entity_extraction.RELATION_SCHEMA, target="protein:ccstp"),
    ]
    result = entity_extraction._dedupe_claims(claims)
    statements = [item["statement"] for item in result]
    assert sum("催化效率" in item for item in statements) == 1
    assert any("50 倍" in item for item in statements)
    assert any("3 倍" in item for item in statements)
    assert any("R242A" in item and "二聚体界面" in item for item in statements)
    assert not any("论文研究了" in item for item in statements)
    assert sum(item["scope"].get("schema") == entity_extraction.RELATION_SCHEMA for item in result) == 1


@pytest.mark.parametrize("first,second", [
    ("温度为 20°C。", "温度为 25°C。"),
    ("样品质量为 2 mg。", "样品质量为 2 g。"),
    ("温度为 −20°C。", "温度为 20°C。"),
    ("压力从 2 增至 3。", "压力从 3 增至 2。"),
    ("样本的尺寸有改变。", "样本的尺寸没有改变。"),
    ("The sample changed.", "The sample did not change."),
    ("样本的长度增加 2 倍。", "样本的长度降低 2 倍。"),
])
def test_deduplication_keeps_distinct_observations(first, second):
    claims = [{"statement": text, "scope": {}, "evidence_ids": ["shared"]} for text in (first, second)]
    assert entity_extraction._dedupe_claims([*claims, claims[0]]) == claims


def test_extra_attributes_capture_unlisted_entity_properties(tmp_path, monkeypatch):
    wiki = PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    wiki.save_entity_extraction("protein", {
        "enabled": True, "standalone": True, "description": "蛋白",
        "fields": [], "relations": [],
    }, actor="tester")
    passage = "CcStP was expressed in E. coli and purified as a dimer."
    record = {"metadata": {"title": "Test paper"}, "l2_chunks": [{"chunk_id": "chunk-1", "text": passage}]}
    library = SimpleNamespace(
        get_record=lambda *args, **kwargs: record,
        ensure_evidence_for_references=lambda doc_id, chunk_ids: {
            "chunk_evidence_ids": {chunk_id: "ev-1" for chunk_id in chunk_ids},
        },
    )

    async def fake_model(workdir, rules, pieces):
        return [{
            "type_id": "protein", "name": "CcStP", "aliases": [], "identifier": "",
            "summary": "", "statement": "CcStP 在大肠杆菌中表达并纯化为二聚体。",
            "source": "S1", "quote": passage, "fields": [], "relations": [],
            "attributes": [
                {"name": "表达系统", "value": "E. coli"},
                {"name": "寡聚状态", "value": "dimer"},
            ],
        }]

    monkeypatch.setattr(entity_extraction, "_extract", fake_model)
    pages, _claims, warnings = asyncio.run(entity_extraction.extract_entity_operations(
        wiki, library, "paper-demo",
    ))
    assert warnings == []
    fields = pages[0]["page"]["claims"][0]["scope"]["profile_fields"]
    assert fields["表达系统"] == "E. coli"
    assert fields["寡聚状态"] == "dimer"


def test_layout_identity_retains_ambiguous_labels():
    assert entity_extraction._mutation_token("Example A123V G124R") == "Example A123V G124R"
    assert entity_extraction._layout_term("compound", "X 5 ′") == "x 5′"
    assert entity_extraction._layout_term("compound", "A-B") != "ab"


def test_measurement_dedupe_normalizes_units_and_metric_aliases():
    def measurement(metric, value, unit, participant="", condition=""):
        return {
            "claim_id": f"{metric}-{value}-{unit}-{condition}"[:40],
            "statement": f"{metric} = {value} {unit}",
            "origin": entity_extraction.ORIGIN,
            "scope": {
                "schema": entity_extraction.MEASUREMENT_SCHEMA,
                "metrics": [{"metric": metric, "value": value, "unit": unit}],
                "measurement": {"participant": participant, "notes": condition},
                "assay": {"reaction": condition},
            },
            "evidence_ids": ["e1"],
        }

    result = entity_extraction._dedupe_claims([
        measurement("Kiu", 0.021, "mM", "GL", "phosphorolysis"),
        measurement("Kiuc", 0.021, "mM", "GL", "phosphorolysis"),
        measurement("kcat X1P", 2.8, "10^-3 s^-1", "X1P", "synthesis"),
        measurement("kcat X1P", 0.0028, "s−1", "X1P", "synthesis"),
        measurement("specific activity", 24, "units/mg", "starch", "phosphorolysis"),
        measurement("purification yield", 50, "%", "protein", "E. coli"),
    ])
    assert len(result) == 4
    assert sum("kcat X1P" in item["statement"] for item in result) == 1
    assert sum("Ki" in item["statement"] for item in result) == 1


def test_same_alias_across_entity_types_stays_separate(tmp_path, monkeypatch):
    wiki = PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    for kind in ("protein", "compound"):
        wiki.save_entity_extraction(kind, {
            "enabled": True, "standalone": True, "description": kind,
            "fields": [], "relations": [],
        }, actor="tester")
    passage = "The protein GL and the compound GL were both measured."
    record = {"metadata": {"title": "Test paper"}, "l2_chunks": [{"chunk_id": "chunk-1", "text": passage}]}
    library = SimpleNamespace(
        get_record=lambda *args, **kwargs: record,
        ensure_evidence_for_references=lambda doc_id, chunk_ids: {
            "chunk_evidence_ids": {chunk_id: "ev-1" for chunk_id in chunk_ids},
        },
    )

    async def fake_model(workdir, rules, pieces):
        base = {"identifier": "", "aliases": [], "summary": "", "relations": [],
                "source": "S1", "quote": passage, "name": "GL"}
        return [
            {**base, "type_id": "protein", "statement": "蛋白 GL 被测定。", "fields": []},
            {**base, "type_id": "compound", "statement": "化合物 GL 被测定。", "fields": []},
        ]

    monkeypatch.setattr(entity_extraction, "_extract", fake_model)
    pages, _claims, _warnings = asyncio.run(entity_extraction.extract_entity_operations(
        wiki, library, "paper-demo",
    ))
    assert sorted(operation["page"]["page_type"] for operation in pages) == ["compound", "protein"]
    assert len({operation["page"]["canonical_key"] for operation in pages}) == 2
