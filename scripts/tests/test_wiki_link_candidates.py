import pytest

from tcode_agent.server.paper_wiki_loader import paper_wiki_module


def _selection(wiki, proposal):
    return {"operations": [
        {
            "operation_index": item["operation_index"],
            "include_operation": True,
            "include_page_fields": True,
            "accepted_claim_change_ids": [
                change["change_id"] for change in item["claim_changes"]
            ],
        }
        for item in wiki.get_proposal(proposal["proposal_id"])["review_model"]["operations"]
    ]}


@pytest.mark.parametrize("trigger_kind", ["paper_extraction", "paper_ingest"])
def test_import_prefills_existing_entity_link_candidate(tmp_path, trigger_kind):
    wiki = paper_wiki_module().PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    protein = wiki.save_page({
        "page_type": "protein", "title": "CcStP", "canonical_key": "protein:test",
        "summary": "A starch phosphorylase.",
    }, actor="tester")
    proposal = wiki.stage_proposal(
        operations=[{"type": "upsert_page", "page": {
            "page_type": "mutation", "title": "CcStP H334N", "canonical_key": "mutation:test",
            "content": "## 变体与编号\n\nH334N 属于 CcStP。\n\n对应蛋白：CcStP。",
        }}],
        trigger_kind=trigger_kind, trigger_doc_ids=[], created_by="tester", require_evidence=False,
    )
    operation = proposal["operations"][0]
    candidates = operation["link_candidates"]
    assert [item["label"] for item in candidates] == ["CcStP"]
    assert candidates[0]["targets"] == [
        {"page_id": protein["page_id"], "title": "CcStP", "page_type": "protein"}
    ]
    # A hint never edits the draft or preselects a link.
    assert "wiki:" not in operation["page"]["content"]
    assert wiki.get_proposal(proposal["proposal_id"])["status"] == "pending_review"

    choice = candidates[0]
    wiki.approve_and_apply_proposal(
        proposal["proposal_id"], expected_hash=proposal["proposal_hash"], actor="reviewer",
        selection=_selection(wiki, proposal),
        entity_links={"0": [{"start": choice["start"], "label": choice["label"], "page_id": protein["page_id"]}]},
    )
    pages = wiki.list_pages()["pages"]
    mutation = next(page for page in pages if page["page_type"] == "mutation")
    assert f"[CcStP](wiki:{protein['page_id']})" in wiki.get_page(mutation["page_id"])["content"]


def test_import_suggests_link_to_another_new_page_and_skips_self(tmp_path):
    wiki = paper_wiki_module().PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    proposal = wiki.stage_proposal(
        operations=[
            {"type": "upsert_page", "page": {
                "page_type": "mutation", "title": "CcStP H334N", "canonical_key": "mutation:new-a",
                "content": "H334N 属于 CcStP，参见 CcStP。",
            }},
            {"type": "upsert_page", "page": {
                "page_type": "protein", "title": "CcStP", "canonical_key": "protein:new-b",
                "content": "CcStP 是一个蛋白。",
            }},
        ],
        trigger_kind="paper_ingest", trigger_doc_ids=[], created_by="tester", require_evidence=False,
    )
    first = proposal["operations"][0]
    suggest = next(item for item in first["link_candidates"] if item["label"] == "CcStP")
    assert suggest["targets"][0]["page_id"] == "@1"
    assert "link_candidates" not in proposal["operations"][1] or all(
        target["page_id"] != "@0" for item in proposal["operations"][1].get("link_candidates", []) for target in item["targets"]
    )
    wiki.approve_and_apply_proposal(
        proposal["proposal_id"], expected_hash=proposal["proposal_hash"], actor="reviewer",
        selection=_selection(wiki, proposal),
        entity_links={"0": [{"start": suggest["start"], "label": suggest["label"], "page_id": "@1"}]},
    )
    pages = {page["title"]: page for page in wiki.list_pages()["pages"]}
    content = wiki.get_page(pages["CcStP H334N"]["page_id"])["content"]
    assert f"[CcStP](wiki:{pages['CcStP']['page_id']})" in content


def test_short_generic_labels_are_not_suggested(tmp_path):
    wiki = paper_wiki_module().PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    wiki.save_page({"page_type": "reading", "title": "WT", "canonical_key": "reading:wt"}, actor="tester")
    proposal = wiki.stage_proposal(
        operations=[{"type": "upsert_page", "page": {
            "page_type": "mutation", "title": "Example", "canonical_key": "mutation:example",
            "content": "WT 是对照。",
        }}],
        trigger_kind="paper_ingest", trigger_doc_ids=[], created_by="tester", require_evidence=False,
    )
    assert not proposal["operations"][0].get("link_candidates")
