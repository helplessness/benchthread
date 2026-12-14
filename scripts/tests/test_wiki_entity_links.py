import asyncio
from types import SimpleNamespace

import pytest

from plugins.paper_research_workflow.plugin import PaperResearchWorkflowPlugin, PaperWikiGetPageTool
from plugins.paper_research_workflow.wiki.store import PaperWikiStore, WikiConflictError
from tcode_agent.tools.base import ToolContext
from tcode_agent.types import Message, ToolCall


@pytest.fixture
def wiki(tmp_path):
    return PaperWikiStore(
        library_root=tmp_path / "library", workdir=str(tmp_path), vector_search_enabled=False,
    )


def stage(wiki):
    return wiki.stage_proposal(
        operations=[
            {"type": "upsert_page", "page": {"title": "Example variant", "content": "See Example protein."}},
            {"type": "upsert_page", "page": {"title": "Example protein", "content": "See Example variant."}},
        ],
        trigger_kind="manual", trigger_doc_ids=[], created_by="agent", require_evidence=False,
    )


def test_reading_links_cover_article_text_without_changing_the_record(wiki):
    def entry(title, *aliases):
        return wiki.save_page({"title": title, "aliases": list(aliases)}, actor="reviewer")

    target = entry("Example protein", "EP", "EP-2", "示例蛋白", "Unused alias", "self alias", "shared", "X")
    other = entry("Other", "SHARED")
    paper = entry("Paper entry")
    source = wiki.save_page({
        "title": "Source", "aliases": ["Self Alias"],
        "summary": "与EP有关, X, shared, SELF ALIAS.",
        "claims": [{"statement": "示例蛋白", "scope": {"profile_fields": {"name": "ＥＰ-２"}}}],
        "content": "Other. Example  protein. [EP](wiki:missing) `Unused alias`.",
    }, actor="reviewer")
    result = wiki.article_reading_links({
        **source, "article": {"references": [{"abstract": "Paper entry."}]},
    })
    labels = {entry["page_id"]: entry["labels"] for entry in result["inline_entities"]}
    assert labels[target["page_id"]] == ["EP", "Example protein", "示例蛋白", "EP-2"]
    assert labels[other["page_id"]] == ["Other"]
    assert labels[paper["page_id"]] == ["Paper entry"]
    assert len(labels) == 3
    assert result["readable_link_ids"] == []
    assert wiki.get_page(source["page_id"]) == source
    assert wiki.article_reading_links({
        **source, "summary": "PEP, EP-T, EP2, EP_S", "content": "", "claims": [],
    })["inline_entities"] == []


def test_detail_links_obey_share_scope_and_current_status(wiki, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from tcode_agent.server import wiki_api
    from tcode_agent.server.wiki_shares import WikiShareScope

    visible = wiki.save_page({"title": "Visible", "page_type": "protein"}, actor="reviewer")
    hidden = wiki.save_page({"title": "Hidden", "page_type": "gene"}, actor="reviewer")
    visible_id, hidden_id = visible["page_id"], hidden["page_id"]
    source = wiki.save_page({
        "title": "Source", "summary": "Visible and Hidden",
        "content": f"[first](wiki:{visible_id}) [second](wiki:{hidden_id})",
    }, actor="reviewer")
    access = SimpleNamespace(store=wiki, scope=None)
    monkeypatch.setattr(wiki_api, "_paper_wiki_access_for_request", lambda *a, **kw: access)
    app = FastAPI()
    app.include_router(wiki_api.router)
    client = TestClient(app)

    def detail():
        response = client.get(f"/api/paper-wiki/pages/{source['page_id']}")
        assert response.status_code == 200
        return response.json()

    assert set(detail()["readable_link_ids"]) == {visible_id, hidden_id}
    access.scope = WikiShareScope("shared", "tenant", "owner", "ws",
                                  frozenset([source["page_id"]]), frozenset(["protein"]), ("share",))
    scoped = detail()
    assert scoped["readable_link_ids"] == [visible_id]
    assert scoped["inline_entities"] == [{
        "title": "Visible", "page_type": "protein", "page_id": visible_id, "labels": ["Visible"],
    }]
    wiki.archive_page(visible_id, actor="reviewer")
    scoped = detail()
    assert scoped["readable_link_ids"] == scoped["inline_entities"] == []


def test_saved_manual_link_is_immediately_readable(wiki, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from tcode_agent.server import wiki_api

    source = wiki.save_page({"title": "Source", "content": "Nonstandard label."}, actor="reader")
    target = wiki.save_page({"title": "Destination"}, actor="reader")
    monkeypatch.setattr(wiki_api, "_paper_wiki_store_for_request",
                        lambda *args: (wiki, SimpleNamespace(user_id="reader")))
    monkeypatch.setattr(wiki_api, "_schedule_paper_wiki_vector_rebuild", lambda *args, **kwargs: None)
    app = FastAPI()
    app.include_router(wiki_api.router)
    response = TestClient(app).post(f"/api/paper-wiki/pages/{source['page_id']}/entity-links", json={
        "revision": source["revision"],
        "links": [{"start": 0, "label": "Nonstandard label", "page_id": target["page_id"]}],
    })
    assert response.status_code == 200
    assert response.json()["readable_link_ids"] == [target["page_id"]]


@pytest.mark.parametrize("approve_target", [True, False])
def test_proposal_links_to_new_selected_page(wiki, approve_target):
    proposal = stage(wiki)
    options = wiki.entity_link_options(proposal_id=proposal["proposal_id"], operation_index=0)
    mention = options["mentions"][0]
    assert mention["targets"][0]["page_id"] == "@1"
    result = wiki.approve_and_apply_proposal(
        proposal["proposal_id"], expected_hash=options["proposal_hash"], actor="reviewer",
        entity_links={"0": [{"start": mention["start"], "label": mention["label"], "page_id": "@1"}]},
        selection={"operations": [{"operation_index": 0, "include_operation": True},
                                  {"operation_index": 1, "include_operation": approve_target}]},
    )
    source, *targets = result["applied_page_ids"]
    expected = f"See [Example protein](wiki:{targets[0]})." if approve_target else "See Example protein."
    assert wiki.get_page(source)["content"] == expected


def test_old_page_link_edit_is_versioned_and_only_changes_body(wiki):
    target = wiki.save_page({"title": "Example protein", "aliases": ["EP"]}, actor="reviewer")
    source = wiki.save_page(
        {"title": "Example variant", "content": "`EP` [EP](https://example.org) 与EP。\n\n~~~\nEP\n~~~",
         "claims": [{"statement": "A claim."}]},
        actor="reviewer",
    )
    options = wiki.entity_link_options(page_id=source["page_id"])
    assert len(options["mentions"]) == 1
    mention = options["mentions"][0]
    choices = [{"start": mention["start"], "label": "EP", "page_id": target["page_id"]}]
    updated = wiki.add_entity_links(source["page_id"], actor="reviewer", expected_revision=options["revision"], choices=choices)
    assert updated["content"] == source["content"].replace("与EP", f"与[EP](wiki:{target['page_id']})")
    for field in ("summary", "claims", "evidence_ids", "source_doc_ids", "title"):
        assert updated[field] == source[field]
    with pytest.raises(WikiConflictError, match="正文已更新"):
        wiki.add_entity_links(source["page_id"], actor="reviewer", expected_revision=options["revision"], choices=choices)
    rolled = wiki.rollback_page(source["page_id"], source["revision"], actor="reviewer")
    assert rolled["content"] == source["content"]


@pytest.mark.parametrize("trigger_kind", ["manual", "topic_synthesis"])
def test_proposal_omits_links_from_unselected_claims(wiki, trigger_kind):
    target = wiki.save_page({"title": "Target entry"}, actor="reviewer")
    proposal = wiki.stage_proposal(
        operations=[{"type": "upsert_page", "page": {
            "title": "Draft entry", "canonical_key": "research-topic:partial-fixture",
            "content": "A kept claim.\n\nSee Target entry.",
            "claims": [{"statement": "A kept claim."}, {"statement": "See Target entry."}],
        }}], trigger_kind=trigger_kind, trigger_doc_ids=[], created_by="agent", require_evidence=False,
    )
    options = wiki.entity_link_options(proposal_id=proposal["proposal_id"], operation_index=0)
    where = options["mentions"][0]
    first_claim = proposal["review_model"]["operations"][0]["claim_changes"][0]
    applied = wiki.approve_and_apply_proposal(
        proposal["proposal_id"], expected_hash=options["proposal_hash"], actor="reviewer",
        selection={"operations": [{
            "operation_index": 0, "include_operation": True,
            "accepted_claim_change_ids": [first_claim["change_id"]],
        }]},
        entity_links={"0": [{"start": where["start"], "label": where["label"], "page_id": target["page_id"]}]},
    )
    assert "(wiki:" not in wiki.get_page(applied["applied_page_ids"][0])["content"]


def test_retain_unselected_rebases_and_can_finish(wiki):
    proposal = wiki.stage_proposal(
        operations=[{"type": "upsert_page", "page": {
            "title": "Draft", "canonical_key": "research-topic:draft",
            "claims": [{"statement": "First."}, {"statement": "Second."}],
        }}, {"type": "upsert_page", "page": {"title": "Other"}}],
        trigger_kind="manual", trigger_doc_ids=[], created_by="agent", require_evidence=False,
    )
    first = proposal["review_model"]["operations"][0]["claim_changes"][0]
    applied = wiki.approve_and_apply_proposal(
        proposal["proposal_id"], expected_hash=proposal["proposal_hash"], actor="reviewer",
        retain_unselected=True, selection={"operations": [{
            "operation_index": 0, "include_operation": True,
            "accepted_claim_change_ids": [first["change_id"]],
        }]},
    )
    pid, = applied["applied_page_ids"]
    assert len(wiki.get_page(pid)["claims"]) == 1
    child = wiki.get_proposal(applied["remaining_proposal_id"])
    assert child["parent_proposal_id"] == proposal["proposal_id"]
    updated, other = child["review_model"]["operations"]
    assert not updated["is_new"] and other["is_new"]
    assert [c["after"]["statement"] for c in updated["claim_changes"]] == ["Second."]
    pending = wiki.list_proposals(status="pending_review")["proposals"][0]
    assert pending["claim_count"] == 2
    assert pending["claim_change_count"] == child["review_model"]["change_count"] == 1
    finished = wiki.approve_and_apply_proposal(
        child["proposal_id"], expected_hash=child["proposal_hash"], actor="reviewer",
        retain_unselected=True, selection={"operations": [
            {"operation_index": 0, "accepted_claim_change_ids": [updated["claim_changes"][0]["change_id"]]},
            {"operation_index": 1, "include_operation": True},
        ]})
    assert not finished.get("remaining_proposal_id")
    assert len(wiki.get_page(pid)["claims"]) == 2


def test_topic_proposal_relocates_link_when_earlier_claim_is_excluded(wiki):
    target = wiki.save_page({"title": "Target entry"}, actor="reviewer")
    proposal = wiki.stage_proposal(
        operations=[{"type": "upsert_page", "page": {
            "title": "Topic entry", "canonical_key": "research-topic:fixture",
            "claims": [{"statement": "Omit this claim."}, {"statement": "See Target entry."}],
        }}], trigger_kind="topic_synthesis", trigger_doc_ids=[], created_by="agent", require_evidence=False,
    )
    options = wiki.entity_link_options(proposal_id=proposal["proposal_id"], operation_index=0)
    mention = options["mentions"][0]
    keep = proposal["review_model"]["operations"][0]["claim_changes"][1]
    applied = wiki.approve_and_apply_proposal(
        proposal["proposal_id"], expected_hash=options["proposal_hash"], actor="reviewer",
        selection={"operations": [{
            "operation_index": 0, "include_operation": True,
            "accepted_claim_change_ids": [keep["change_id"]],
        }]},
        entity_links={"0": [{"start": mention["start"], "label": mention["label"], "page_id": target["page_id"]}]},
    )
    content = wiki.get_page(applied["applied_page_ids"][0])["content"]
    assert content == f"## 综合结论\n\n- See [Target entry](wiki:{target['page_id']})."


def test_agent_reads_only_requested_link_and_respects_scope(wiki, monkeypatch):
    for page in [
        {"page_id": "a", "title": "Main entry", "content": "See [Related entry](wiki:b)."},
        {"page_id": "b", "title": "Related entry", "content": "Additional context. [Third](wiki:c)."},
        {"page_id": "c", "title": "Third entry", "content": "Third text."},
    ]:
        wiki.save_page(page, actor="reviewer")
    plugin = SimpleNamespace(library_wiki_enabled=True, wiki_store=lambda _: wiki)
    policy = PaperResearchWorkflowPlugin._wiki_runtime_policy_note(plugin, "paper_auto_coordinator")
    assert "当前页足够时不补读" in policy
    assert "linked_page_id" in policy
    tool = PaperWikiGetPageTool(plugin)
    context = ToolContext("session", "answer", "paper_auto_coordinator", None, call_id="next",
                          extra={"workdir": wiki.workdir.as_posix()})
    run = lambda **args: asyncio.run(tool.execute(args, context))
    first = run(page_id="a")
    assert first.metadata["entity_links"] == [{"page_id": "b", "label": "Related entry"}]
    assert "Additional context." not in first.output
    assert "目标不在" in run(page_id="a", linked_page_id="c").output
    next_page = run(page_id="a", linked_page_id="b")
    assert next_page.metadata["page_id"] == "b"
    assert "Additional context." in next_page.output
    assert "linked_page_id=" not in next_page.output
    call = ToolCall(tool.id, "previous", {"page_id": "a", "linked_page_id": "b"}, metadata=next_page.metadata)
    context.messages = [Message("user", "question"), Message("assistant", "", tool_calls=[call])]
    assert "本轮已" in run(page_id="b", linked_page_id="c").output
    context.messages = []
    monkeypatch.setattr(tool, "_shared_scopes", lambda _: [SimpleNamespace(
        source_id="share", permits_page=lambda page: page["page_id"] == "a",
    )])
    monkeypatch.setattr(tool, "_shared_store", lambda _: wiki)
    result = run(page_id="a", source_id="share", linked_page_id="b")
    assert "目标 Wiki 条目不可用" in result.output
    assert not result.metadata


def test_search_filters_type_before_limiting(wiki):
    wiki.save_page({"title": "Example protein", "page_type": "protein"}, actor="reviewer")
    wiki.save_page({"title": "Example concept", "page_type": "reading"}, actor="reviewer")
    hits = wiki.search("Example", page_type="protein", limit=1)["hits"]
    assert [hit["title"] for hit in hits] == ["Example protein"]
