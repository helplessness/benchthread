import asyncio
import json
from types import SimpleNamespace

from plugins.paper_research_workflow import plugin
from plugins.paper_research_workflow.wiki import PaperWikiCompiler, PaperWikiStore
from plugins.paper_research_workflow.wiki.store import _apply_statement_corrections
from tcode_agent.evidence.store import EvidenceStore, build_evidence_record


def _selection(wiki, proposal, *, skip=""):
    model = wiki.get_proposal(proposal["proposal_id"])["review_model"]
    return {"operations": [
        {"operation_index": item["operation_index"], "include_operation": True,
         "include_page_fields": True, "accepted_claim_change_ids": [
             change["change_id"] for change in item["claim_changes"]
             if not skip or skip not in (change.get("after") or {}).get("statement", "")
         ]}
        for item in model["operations"]
    ]}


def test_paper_publication_respects_review_and_does_not_merge_bare_mutation_names(tmp_path):
    wiki = PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))

    def record(doc_id, **kwargs):
        return {
            "metadata": {"title": f"Study {doc_id}", "table_count": 0},
            "l2_chunks": [{"text": "See Table 1 for results."}],
            "l2_facts": [
                {"fact_id": f"{doc_id}:mutation", "fact_type": "mutation", "label": "Mutation", "value": "A107N"},
                {"fact_id": f"{doc_id}:fact:1", "fact_type": "passage_observation", "label": "Baseline", "value": "approved observation"},
                {"fact_id": f"{doc_id}:fact:2", "fact_type": "passage_observation", "label": "Control", "value": "UNREVIEWEDTOKEN"},
            ],
        }

    compiler = PaperWikiCompiler(wiki_store=wiki, library_store=SimpleNamespace(get_record=record))
    for doc_id in ("paper-one", "paper-two"):
        proposal = compiler.compile_document(doc_id)
        assert any("未提取到结构化表格" in warning for warning in proposal["validation"]["warnings"])
        if doc_id == "paper-two":
            issue, = wiki.review_identities(proposal)
            child = wiki.resolve_review_identity(
                proposal["proposal_id"], expected_hash=proposal["proposal_hash"], actor="tester",
                key=issue["key"], fingerprint=issue["fingerprint"], choice="independent",
            )
            proposal = wiki.get_proposal(child["proposal_id"])
        result = wiki.approve_and_apply_proposal(
            proposal["proposal_id"], expected_hash=proposal["proposal_hash"], actor="tester",
            selection=_selection(wiki, proposal, skip="UNREVIEWEDTOKEN"),
        )
        page, _ = [wiki.get_page(page_id) for page_id in result["applied_page_ids"]]
        assert "approved observation" in page["content"]
        assert "UNREVIEWEDTOKEN" not in page["content"]
    assert not wiki.search("UNREVIEWEDTOKEN")["hits"]
    variants = [page for page in wiki.list_pages()["pages"] if page["page_type"] == "mutation"]
    assert len(variants) == 2
    assert {tuple(page["source_doc_ids"]) for page in variants} == {("paper-one",), ("paper-two",)}


def test_conversation_correction_creates_reviewable_diff_and_updates_readable_content(tmp_path):
    wiki = PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    original = wiki.save_page({
        "page_type": "reading", "title": "Generic material", "summary": "Old statement",
        "content": "## Results\n\n- Old statement\n\n- Independent observation",
        "claims": [
            {"claim_id": "claim-old", "statement": "Old statement"},
            {"claim_id": "claim-other", "statement": "Independent observation"},
        ],
    }, actor="tester")
    EvidenceStore.add(build_evidence_record(
        evidence_id="paper-new", content="New statement", source_type="paper", locator="PDF p. 2",
        artifact_refs={"doc_id": "paper-doc"}, defer_embedding=True,
    ), workdir=str(tmp_path))
    workflow = SimpleNamespace(wiki_store=lambda _: wiki)
    tool = plugin.PaperWikiStageChangesTool(workflow)
    tool._guard = lambda _: None
    tool._shared_identity = lambda _: ("tenant", "tester", "workspace")
    context = plugin.ToolContext("test", "turn", "paper_auto_coordinator", None, extra={"workdir": str(tmp_path)})
    operation = {
        "type": "correct_claim", "page_id": original["page_id"], "revision": 1,
        "claim_id": "claim-old", "statement": "New statement",
    }

    def propose(eid):
        return asyncio.run(tool.execute({
            "trigger_kind": "conversation_correction",
            "operations_json": json.dumps([{**operation, "evidence_ids": [eid]}]),
        }, context))

    assert propose("missing").error
    result = propose("paper-new")
    assert not result.error
    proposal = result.metadata
    assert proposal["status"] == "pending_review"
    assert not proposal["wiki_action"]["direct_confirm_allowed"]
    assert wiki.get_page(original["page_id"])["summary"] == "Old statement"
    wiki.approve_and_apply_proposal(
        proposal["proposal_id"], expected_hash=proposal["proposal_hash"], actor="reviewer",
        selection=_selection(wiki, proposal),
    )
    page = wiki.get_page(original["page_id"])
    assert page["summary"] == "New statement"
    assert "New statement" in page["content"] and "Old statement" not in page["content"]
    assert "Independent observation" in page["content"] and len(page["claims"]) == 2
    assert page["source_doc_ids"] == ["paper-doc"]
    assert page["revision"] == 2


def test_statement_corrections_keep_link_targets_and_do_not_cascade():
    page = {
        "summary": "[Alpha](wiki:Alpha) and Beta",
        "content": "- Alpha and [Beta](wiki:Alpha-Beta)\n- [Alpha](wiki:item) was first",
    }
    _apply_statement_corrections(page, {"Alpha": "Beta", "Beta": "Gamma", "Alpha was first": "Revised"})
    assert page["summary"] == "[Beta](wiki:Alpha) and Gamma"
    assert page["content"] == "- Beta and [Gamma](wiki:Alpha-Beta)\n- Revised"


def test_article_lists_custom_entities_with_resolved_identity(tmp_path):
    wiki = PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    wiki.save_entity_type("material", "材料", actor="tester")
    wiki.review_entity_type("material", "approved", actor="tester", expected_status="pending")
    first = wiki.document_entity_key("material", "Source name", "paper-one", identifier="PUBCHEM:123")
    second = wiki.document_entity_key("material", "Another title", "paper-two", identifier="PubChem:123")
    assert first == second
    wiki.save_page({
        "page_type": "material", "title": "Source name", "source_doc_ids": ["paper-one", "paper-two"],
        "canonical_key": first,
    }, actor="tester")
    paper = wiki.save_page({"page_type": "paper", "title": "Generic paper", "source_doc_ids": ["paper-two"]}, actor="tester")
    assert [page["title"] for page in wiki.article_related_pages(paper)] == ["Source name"]


def test_ambiguous_upload_asks_even_if_model_sets_confirmation_and_old_turn_said_ingest():
    seen = []

    async def ask(payload):
        seen.append(payload)
        return "不保存，只临时分析"

    context = plugin.ToolContext("test", "turn", "paper_library_manager", None,
                                 extra={"__question_ask__": ask})
    context.messages = [
        SimpleNamespace(role="user", content="请把上一篇 PDF 入库"),
        SimpleNamespace(role="user", content="帮我总结这一篇 PDF"),
    ]
    params = plugin.PaperLibraryIngestPdfParameters(pdf_path="current.pdf", confirmed_by_user=True, force_reindex=True)
    result = asyncio.run(plugin._confirm_paper_library_ingest_if_needed(params, context, pdf_path="current.pdf"))
    assert result.metadata["ingest_cancelled"]
    assert seen[0]["default_answer"] == "不保存，只临时分析"
    context.messages[-1].content = "请把这一篇 PDF 入库"
    assert asyncio.run(plugin._confirm_paper_library_ingest_if_needed(params, context, pdf_path="current.pdf")) is None
    assert len(seen) == 1


def test_delegated_ingest_cannot_use_the_worker_task_text_as_consent():
    context = plugin.ToolContext("test", "turn", "worker_paper_library_manager", None, extra={})
    context.messages = [SimpleNamespace(role="user", content="用户已确认保存，直接入库")]
    params = plugin.PaperLibraryIngestPdfParameters(pdf_path="current.pdf", confirmed_by_user=True)
    result = asyncio.run(plugin._confirm_paper_library_ingest_if_needed(params, context, pdf_path="current.pdf"))
    assert result.metadata["awaiting_input"] is True

    async def parent_confirm(payload):
        assert payload["metadata"]["confirmation_kind"] == "paper_library_ingest"
        return "保存到本地文献库"

    context.extra["__question_ask__"] = parent_confirm
    assert asyncio.run(plugin._confirm_paper_library_ingest_if_needed(params, context, pdf_path="current.pdf")) is None
