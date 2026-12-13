import asyncio
import json
from types import SimpleNamespace

from plugins.paper_research_workflow import plugin
from tcode_agent.evidence import EvidenceStore
from tcode_agent.server.paper_wiki_loader import paper_wiki_module
from tcode_agent.types import Message


def _selection(wiki, proposal):
    return {"operations": [
        {
            "operation_index": operation["operation_index"],
            "include_operation": True,
            "include_page_fields": True,
            "accepted_claim_change_ids": [
                change["change_id"] for change in operation["claim_changes"]
            ],
        }
        for operation in wiki.get_proposal(proposal["proposal_id"])["review_model"]["operations"]
    ]}


def _context(tmp_path, messages):
    return plugin.ToolContext(
        "session", "turn", "paper_auto_coordinator", None,
        extra={"workdir": str(tmp_path)}, messages=messages,
    )


def _tool(wiki):
    tool = plugin.PaperWikiStageChangesTool(SimpleNamespace(wiki_store=lambda _: wiki))
    tool._guard = lambda _: None
    tool._shared_identity = lambda _: ("tenant", "tester", "workspace")
    return tool


def _page(wiki):
    return wiki.save_page({
        "page_type": "reading", "title": "CcStP project entry",
        "summary": "Protein of interest.", "content": "## Notes\n\nExisting note.",
        "claims": [{"claim_id": "claim-old", "statement": "Existing note."}],
    }, actor="tester")


def test_user_confirmation_requires_verbatim_and_explicit_write_intent(tmp_path):
    wiki = paper_wiki_module().PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    page = _page(wiki)
    tool = _tool(wiki)
    quote = "项目中的 WT-1 指 CcStP 的未改造构建"
    operation = {
        "type": "correct_claim", "page_id": page["page_id"], "revision": 1,
        "statement": "项目内 WT-1 指 CcStP 的未改造构建",
        "source": {"kind": "user_confirmation", "quote": quote},
        "section": "项目约定", "fields": {"别名": "WT-1"},
    }

    context = _context(tmp_path, [Message("user", f"我记得{quote}", id="m1")])
    result = asyncio.run(tool.execute({
        "trigger_kind": "conversation_correction",
        "operations_json": json.dumps([operation]),
    }, context))
    assert result.error == "user confirmation is not explicit"

    context = _context(tmp_path, [Message("user", f"请把这条写入 Wiki：{quote}", id="m2")])
    result = asyncio.run(tool.execute({
        "trigger_kind": "conversation_correction",
        "operations_json": json.dumps([operation]),
    }, context))
    assert not result.error, result.output
    proposal = result.metadata
    claim = proposal["operations"][0]["page"]["claims"][-1]
    assert claim["scope"]["source_kind"] == "user_confirmation"
    assert claim["scope"]["entity_section"] == "项目约定"
    assert claim["scope"]["profile_fields"] == {"别名": "WT-1"}
    assert claim["support_status"] == "supported"
    record = EvidenceStore.get(claim["evidence_ids"][0], workdir=str(tmp_path))
    assert record and record.source_type == "conversation" and record.content == quote
    assert record.locator.startswith("用户确认 · ")

    wiki.approve_and_apply_proposal(
        proposal["proposal_id"], actor="reviewer", expected_hash=proposal["proposal_hash"],
        selection=_selection(wiki, proposal),
    )
    published = wiki.get_page(page["page_id"])
    assert any(item["statement"] == "项目内 WT-1 指 CcStP 的未改造构建" for item in published["claims"])
    assert published["source_doc_ids"] == []


def test_user_confirmation_rejects_invented_quote(tmp_path):
    wiki = paper_wiki_module().PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    page = _page(wiki)
    tool = _tool(wiki)
    operation = {
        "type": "correct_claim", "page_id": page["page_id"], "revision": 1,
        "statement": "用户确认的陈述",
        "source": {"kind": "user_confirmation", "quote": "用户从未说过这句话"},
    }
    context = _context(tmp_path, [Message("user", "请把这条写入 Wiki：完全不同的内容", id="m3")])
    result = asyncio.run(tool.execute({
        "trigger_kind": "conversation_correction",
        "operations_json": json.dumps([operation]),
    }, context))
    assert "逐字出现" in result.output
    assert not wiki.list_proposals()["proposals"]


def test_web_source_records_url_and_access_time(tmp_path):
    wiki = paper_wiki_module().PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    page = _page(wiki)
    tool = _tool(wiki)
    quote = "CcStP is a starch phosphorylase deposited under accession Q00001."
    operation = {
        "type": "correct_claim", "page_id": page["page_id"], "revision": 1,
        "statement": "数据库条目给出 CcStP 的登录号。",
        "source": {
            "kind": "web", "url": "https://example.org/entries/Q00001",
            "title": "Example protein database", "quote": quote,
            "accessed_at": "2026-12-10T08:00:00+00:00",
        },
        "section": "数据库记录",
    }
    context = _context(tmp_path, [Message("user", "查一下这个蛋白的数据库条目", id="m4")])
    result = asyncio.run(tool.execute({
        "trigger_kind": "conversation_correction",
        "operations_json": json.dumps([operation]),
    }, context))
    assert not result.error, result.output
    proposal = result.metadata
    claim = proposal["operations"][0]["page"]["claims"][-1]
    assert claim["support_status"] == "partially_supported"
    record = EvidenceStore.get(claim["evidence_ids"][0], workdir=str(tmp_path))
    assert record.source_type == "web"
    assert record.source_id == "https://example.org/entries/Q00001"
    assert "访问于 2026-12-10T08:00:00+00:00" in record.locator
    assert claim["scope"]["external_source"]["title"] == "Example protein database"


def test_database_source_uses_identifier(tmp_path):
    wiki = paper_wiki_module().PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    page = _page(wiki)
    tool = _tool(wiki)
    quote = "Entry Q00001: CcStP, starch phosphorylase, Corynebacterium callunae."
    operation = {
        "type": "correct_claim", "page_id": page["page_id"], "revision": 1,
        "statement": "数据库条目记录 CcStP 的名称和物种。",
        "source": {
            "kind": "database", "identifier": "Q00001", "title": "UniProtKB",
            "quote": quote, "accessed_at": "2026-12-10T08:00:00+00:00",
        },
    }
    result = asyncio.run(tool.execute({
        "trigger_kind": "conversation_correction",
        "operations_json": json.dumps([operation]),
    }, _context(tmp_path, [Message("user", "核对一下数据库条目", id="m6")])))
    assert not result.error, result.output
    claim = result.metadata["operations"][0]["page"]["claims"][-1]
    record = EvidenceStore.get(claim["evidence_ids"][0], workdir=str(tmp_path))
    assert record.source_type == "database"
    assert "Q00001" in record.locator


def test_web_source_requires_full_url(tmp_path):
    wiki = paper_wiki_module().PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    page = _page(wiki)
    tool = _tool(wiki)
    operation = {
        "type": "correct_claim", "page_id": page["page_id"], "revision": 1,
        "statement": "外部资料陈述",
        "source": {"kind": "web", "url": "example.org/x", "quote": "This quote is long enough to pass the source check."},
    }
    context = _context(tmp_path, [Message("user", "检索一下", id="m5")])
    result = asyncio.run(tool.execute({
        "trigger_kind": "conversation_correction",
        "operations_json": json.dumps([operation]),
    }, context))
    assert "http(s)" in result.output
    assert not wiki.list_proposals()["proposals"]
