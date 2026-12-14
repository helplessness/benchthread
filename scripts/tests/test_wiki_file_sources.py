import asyncio
import json
from types import SimpleNamespace

from openpyxl import Workbook

from plugins.paper_research_workflow import plugin
from tcode_agent.evidence import EvidenceStore
from tcode_agent.server.paper_wiki_loader import paper_wiki_module
from tcode_agent.types import Message


def _page(wiki, *, allow_files=False):
    if allow_files:
        wiki._set_meta_value("review:policy:v1",json.dumps({"actor":"tester","version":"test",
                             "mode":"auto","types":["reading"],"auto_files":True}))
    return wiki.save_page({
        "page_type": "reading", "title": "H334N",
        "summary": "H334N variant.", "content": "## Notes\n\nExisting note.",
        "claims": [{"claim_id": "claim-old", "statement": "Existing note."}],
    }, actor="tester")


def _tool(wiki):
    tool = plugin.PaperWikiStageChangesTool(SimpleNamespace(wiki_store=lambda _: wiki))
    tool._guard = lambda _: None
    tool._shared_identity = lambda _: ("tenant", "tester", "workspace")
    return tool


def _context(tmp_path):
    return plugin.ToolContext(
        "session", "turn", "paper_synthesis", None,
        extra={"workdir": str(tmp_path)}, messages=[Message("user", "把这条结论写入 Wiki", id="m1")],
    )


def _operation(page, *, path="results.csv", locator="L2", quote="H334N | 0.25 | 0.52", confidence=0.95):
    return {
        "type": "correct_claim", "page_id": page["page_id"], "revision": page["revision"],
        "statement": "H334N 的 Km 为 0.25 mM，kcat 为 0.52 s^-1。",
        "source": {"kind": "file", "path": path, "locator": locator, "quote": quote},
        "section": "动力学", "confidence": confidence,
    }


def _stage(tool, operation, tmp_path):
    return asyncio.run(tool.execute({
        "trigger_kind": "conversation_correction",
        "operations_json": json.dumps([operation]),
    }, _context(tmp_path)))


def test_file_source_auto_updates_low_risk_claim_and_can_undo(tmp_path, monkeypatch):
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    (tmp_path / "results.csv").write_text(
        "variant,km_mM,kcat_s-1\nH334N,0.25,0.52\n", encoding="utf-8",
    )
    wiki = paper_wiki_module().PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    page = _page(wiki, allow_files=True)
    tool = _tool(wiki)

    result = _stage(tool, _operation(page), tmp_path)
    assert not result.error, result.output
    assert result.metadata["status"] == "auto_applied"
    assert "已自动更新" in result.output
    updated = wiki.get_page(page["page_id"])
    claim = next(item for item in updated["claims"] if "0.25" in item["statement"])
    assert claim["scope"]["source_kind"] == "file"
    assert claim["scope"]["external_source"]["title"] == "results.csv"
    assert claim["support_status"] == "partially_supported"
    record = EvidenceStore.get(claim["evidence_ids"][0], workdir=str(tmp_path))
    assert record and record.source_type == "file"
    assert record.source_path == "results.csv"
    assert record.artifact_refs["file_path"].startswith("wiki-sources/")
    assert "L2" in record.locator
    assert record.citations[0]["sha256"]

    updates = wiki.recent_auto_updates()
    assert updates["count"] == 1
    assert updates["updates"][0]["statement"] == claim["statement"]
    assert updates["updates"][0]["can_undo"] is True

    undone = wiki.undo_auto_update(updates["updates"][0]["event_id"], actor="tester")
    assert undone["revision"] > updated["revision"]
    assert not any(item["statement"] == claim["statement"] for item in wiki.get_page(page["page_id"])["claims"])


def test_file_source_preindexes_other_rows_as_evidence_not_wiki_claims(tmp_path, monkeypatch):
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    (tmp_path / "results.csv").write_text(
        "variant,km_mM,kcat_s-1\nH334N,0.25,0.52\nR242A,1.10,0.31\n", encoding="utf-8",
    )
    wiki = paper_wiki_module().PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    page = _page(wiki, allow_files=True)
    result = _stage(_tool(wiki), _operation(page), tmp_path)
    assert result.metadata["status"] == "auto_applied"

    claims = wiki.get_page(page["page_id"])["claims"]
    assert any("H334N" in claim["statement"] for claim in claims)
    assert not any("R242A" in claim["statement"] for claim in claims)

    records = EvidenceStore.load(workdir=str(tmp_path))
    other = next(record for record in records if "R242A" in record.content)
    assert other.source_type == "file"
    assert other.evidence_id.startswith("file-unit-")
    assert other.claims == []
    assert other.metadata["auto_captured"] is True
    assert other.metadata["external_source"]["range"] == "L3"


def test_file_storage_cleanup_keeps_cited_evidence(tmp_path, monkeypatch):
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    (tmp_path / "results.csv").write_text(
        "variant,km_mM,kcat_s-1\nH334N,0.25,0.52\nR242A,1.10,0.31\n", encoding="utf-8",
    )
    wiki = paper_wiki_module().PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    page = _page(wiki, allow_files=True)
    result = _stage(_tool(wiki), _operation(page), tmp_path)
    assert result.metadata["status"] == "auto_applied"

    storage = wiki.file_evidence_storage()
    assert storage["file_evidence_count"] == 2
    assert storage["unreferenced_auto_count"] == 1

    cleaned = wiki.cleanup_file_evidence(ttl_days=30, quota_bytes=0)
    assert cleaned["deleted_evidence"] == 1
    remaining = EvidenceStore.load(workdir=str(tmp_path))
    assert any("H334N" in record.content for record in remaining)
    assert not any("R242A" in record.content for record in remaining)
    assert any("H334N" in claim["statement"] for claim in wiki.get_page(page["page_id"])["claims"])


def test_file_source_accepts_raw_csv_quote_and_rejects_mismatch(tmp_path, monkeypatch):
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    (tmp_path / "results.csv").write_text(
        "variant,km_mM,kcat_s-1\nH334N,0.25,0.52\n", encoding="utf-8",
    )
    wiki = paper_wiki_module().PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    page = _page(wiki, allow_files=True)
    tool = _tool(wiki)

    accepted = _stage(tool, _operation(page, quote="H334N,0.25,0.52"), tmp_path)
    assert not accepted.error, accepted.output
    assert accepted.metadata["status"] == "auto_applied"

    rejected = _stage(tool, _operation(page, quote="H334N | 9.99 | 9.99"), tmp_path)
    assert "逐字" in rejected.output
    assert len(wiki.get_page(page["page_id"])["claims"]) == 2


def test_file_source_accepts_container_path(tmp_path, monkeypatch):
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    (tmp_path / "notes.txt").write_text("H334N | 0.25 | 0.52", encoding="utf-8")
    wiki = paper_wiki_module().PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    page = _page(wiki, allow_files=True)
    result = _stage(_tool(wiki), _operation(
        page, path="/workspace/notes.txt", locator="L1", quote="H334N | 0.25 | 0.52",
    ), tmp_path)
    assert not result.error, result.output
    assert result.metadata["status"] == "auto_applied"


def test_file_source_rejects_path_outside_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    outside = tmp_path.parent / "outside.txt"
    outside.write_text("H334N | 0.25 | 0.52", encoding="utf-8")
    wiki = paper_wiki_module().PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    page = _page(wiki)
    tool = _tool(wiki)

    result = _stage(tool, _operation(page, path="../outside.txt", locator="L1", quote="H334N | 0.25 | 0.52"), tmp_path)
    assert "工作区" in result.output
    assert not wiki.list_proposals()["proposals"]


def test_file_source_xlsx_sheet_range(tmp_path, monkeypatch):
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Kinetics"
    sheet.append(["Variant", "Km", "kcat", "Note"])
    sheet.append(["H334N", 0.25, 0.52, "measured"])
    workbook.save(tmp_path / "results.xlsx")
    wiki = paper_wiki_module().PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    page = _page(wiki, allow_files=True)
    tool = _tool(wiki)

    result = _stage(tool, _operation(
        page, path="results.xlsx", locator="Kinetics!A2:D2",
        quote="H334N | 0.25 | 0.52 | measured",
    ), tmp_path)
    assert not result.error, result.output
    assert result.metadata["status"] == "auto_applied"
    claim = next(item for item in wiki.get_page(page["page_id"])["claims"] if "0.25" in item["statement"])
    record = EvidenceStore.get(claim["evidence_ids"][0], workdir=str(tmp_path))
    assert record and record.citations[0]["sheet"] == "Kinetics"
    assert record.citations[0]["line_start"] == 2


def test_auto_update_api_lists_and_undoes(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from tcode_agent.server import wiki_api

    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    (tmp_path / "results.csv").write_text(
        "variant,km_mM,kcat_s-1\nH334N,0.25,0.52\n", encoding="utf-8",
    )
    wiki = paper_wiki_module().PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    page = _page(wiki, allow_files=True)
    result = _stage(_tool(wiki), _operation(page), tmp_path)
    assert result.metadata["status"] == "auto_applied"

    access = SimpleNamespace(
        store=wiki, scope=None, read_only=False,
        owner_context=SimpleNamespace(user_id="tester"),
    )
    monkeypatch.setattr(wiki_api, "_paper_wiki_access_for_request", lambda *args, **kwargs: access)
    app = FastAPI()
    app.include_router(wiki_api.router)
    client = TestClient(app)

    listed = client.get("/api/paper-wiki/auto-updates")
    assert listed.status_code == 200, listed.text
    updates = listed.json()["updates"]
    assert len(updates) == 1
    assert updates[0]["page_title"] == "H334N"
    assert updates[0]["can_undo"] is True

    undone = client.post(f"/api/paper-wiki/auto-updates/{updates[0]['event_id']}/undo", json={})
    assert undone.status_code == 200, undone.text
    assert not any(
        "0.25" in claim["statement"] for claim in wiki.get_page(page["page_id"])["claims"]
    )


def test_source_upload_preview_search_and_stage_api(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from tcode_agent.server import wiki_api

    wiki = paper_wiki_module().PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    page = _page(wiki)
    access = SimpleNamespace(
        store=wiki, scope=None, read_only=False,
        owner_context=SimpleNamespace(user_id="tester"),
    )
    monkeypatch.setattr(wiki_api, "_paper_wiki_access_for_request", lambda *args, **kwargs: access)
    app = FastAPI()
    app.include_router(wiki_api.router)
    client = TestClient(app)

    uploaded = client.post(
        "/api/paper-wiki/sources/files",
        files={"file": ("results.csv", b"variant,km_mM,kcat_s-1\nH334N,0.25,0.52\nR242A,1.10,0.31\n", "text/csv")},
        data={"workspace_id": ""},
    )
    assert uploaded.status_code == 200, uploaded.text
    body = uploaded.json()
    assert body["indexed_rows"] == 2
    assert [row["locator"] for row in body["preview"]["rows"]] == ["L2", "L3"]

    searched = client.get("/api/paper-wiki/sources/search", params={"q": "R242A"})
    assert searched.status_code == 200, searched.text
    assert searched.json()["rows"][0]["locator"] == "L3"

    staged = client.post("/api/paper-wiki/sources/stage", json={
        "page_id": page["page_id"],
        "revision": page["revision"],
        "statement": "H334N 的 Km 为 0.25 mM，kcat 为 0.52 s^-1。",
        "path": body["path"],
        "locator": "L2",
        "quote": "H334N | 0.25 | 0.52",
        "title": "results.csv",
        "section": "动力学",
    })
    assert staged.status_code == 200, staged.text
    proposal = wiki.get_proposal(staged.json()["proposal_id"])
    claim = proposal["operations"][0]["page"]["claims"][-1]
    assert claim["scope"]["source_kind"] == "file"
    assert claim["evidence_ids"]


def test_source_stage_api_auto_applies_low_risk_file_claim(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from tcode_agent.server import wiki_api

    (tmp_path / "results.csv").write_text(
        "variant,km_mM,kcat_s-1\nH334N,0.25,0.52\n", encoding="utf-8",
    )
    wiki = paper_wiki_module().PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    page = _page(wiki, allow_files=True)
    access = SimpleNamespace(
        store=wiki, scope=None, read_only=False,
        owner_context=SimpleNamespace(user_id="tester", tenant_id="tenant", workspace_id="workspace"),
    )
    monkeypatch.setattr(wiki_api, "_paper_wiki_access_for_request", lambda *args, **kwargs: access)
    monkeypatch.setattr(wiki_api, "_wiki_page_has_active_share", lambda *args, **kwargs: False)
    app = FastAPI()
    app.include_router(wiki_api.router)
    client = TestClient(app)

    staged = client.post("/api/paper-wiki/sources/stage", json={
        "page_id": page["page_id"],
        "revision": page["revision"],
        "statement": "H334N 的 Km 为 0.25 mM，kcat 为 0.52 s^-1。",
        "path": "results.csv",
        "locator": "L2",
        "quote": "H334N | 0.25 | 0.52",
        "title": "results.csv",
        "section": "动力学",
        "confidence": 0.95,
    })
    assert staged.status_code == 200, staged.text
    assert staged.json()["status"] == "auto_applied"
    assert any(
        "0.25" in claim["statement"] for claim in wiki.get_page(page["page_id"])["claims"]
    )
    assert wiki.recent_auto_updates()["count"] == 1


def test_same_row_quotes_survive_reindex_and_rejected_proposal(tmp_path, monkeypatch):
    from tcode_agent.server import wiki_api

    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    (tmp_path / "notes.csv").write_text("sample,observation\nAlpha,first reading and second reading\n")
    wiki = paper_wiki_module().PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    page = _page(wiki, allow_files=True)
    tool = _tool(wiki)
    first = {**_operation(page, path="notes.csv", quote="first reading"), "statement": "第一次读数。"}
    assert _stage(tool, first, tmp_path).metadata["status"] == "auto_applied"
    page = wiki.get_page(page["page_id"])
    claim = next(c for c in page["claims"] if c["statement"] == first["statement"])
    original = claim["evidence_ids"][0]
    owner = SimpleNamespace(user_id="tester", tenant_id="tenant", workspace_id="workspace")
    access = SimpleNamespace(store=wiki, scope=None, read_only=False, owner_context=owner)
    monkeypatch.setattr(wiki_api, "_paper_wiki_access_for_request", lambda *a, **kw: access)
    staged = asyncio.run(wiki_api.stage_wiki_source_file({
        "page_id": page["page_id"], "revision": page["revision"], "path": "notes.csv",
        "locator": "L2", "quote": "second reading", "statement": "第二次读数。", "review_only": True,
    }, None))
    pending = wiki.get_proposal(staged["proposal_id"])
    second = next(c for c in pending["operations"][0]["page"]["claims"] if c["statement"] == "第二次读数。")
    assert second["evidence_ids"] != [original]
    wiki.reject_proposal(staged["proposal_id"], actor="tester", reason="不需要")
    tool._materialize_file_units(wiki, second["scope"]["external_source"], actor="tester")
    assert wiki.evidence_records([original])[0]["content"] == "first reading"
    assert wiki.evidence_records(second["evidence_ids"])[0]["content"] == "second reading"


def test_file_failed_undo_record_cannot_leave_untracked_publish(tmp_path, monkeypatch):
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    (tmp_path / "notes.txt").write_text("A first reading was recorded.")
    wiki = paper_wiki_module().PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    page = _page(wiki, allow_files=True)
    event = wiki._event
    def fail_auto_event(connection, kind, *args, **kwargs):
        if kind == "wiki_auto_update":
            raise RuntimeError("test audit log unavailable")
        return event(connection, kind, *args, **kwargs)
    monkeypatch.setattr(wiki, "_event", fail_auto_event)
    item = {**_operation(page, path="notes.txt", locator="L1", quote="first reading"), "statement": "第一次读数。"}
    result = _stage(_tool(wiki), item, tmp_path)
    assert result.metadata["status"] == "pending_review"
    assert wiki.get_page(page["page_id"])["revision"] == page["revision"]
    assert wiki.recent_auto_updates()["count"] == 0


def test_file_source_low_confidence_goes_to_review(tmp_path, monkeypatch):
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    (tmp_path / "notes.txt").write_text(
        "H334N variant\nKm = 0.25 mM\nkcat = 0.52 s^-1\n", encoding="utf-8",
    )
    wiki = paper_wiki_module().PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    page = _page(wiki, allow_files=True)
    tool = _tool(wiki)

    result = _stage(tool, _operation(
        page, path="notes.txt", locator="L1-L3",
        quote="H334N variant\nKm = 0.25 mM\nkcat = 0.52 s^-1",
        confidence=0.6,
    ), tmp_path)
    assert not result.error, result.output
    assert result.metadata["status"] != "auto_applied"
    assert "把握" in result.metadata["file_pending_reason"]
    assert len(wiki.get_page(page["page_id"])["claims"]) == 1
    proposal = wiki.list_proposals()["proposals"][0]
    assert "把握" in " ".join(proposal["validation"]["warnings"])


def test_answer_is_not_write_consent_and_confidence_is_not_authorization(tmp_path, monkeypatch):
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    (tmp_path / "notes.txt").write_text("Sample A | first | second", encoding="utf-8")
    wiki = paper_wiki_module().PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    page = _page(wiki, allow_files=False)
    op = {**_operation(page, path="notes.txt", locator="L1", quote="Sample A | first | second"),
          "statement":"样品 A 有两次读数。"}
    tool = _tool(wiki)
    context = _context(tmp_path)
    for text in ("请帮我看一下文件里的结果", "更新到 Wiki 的逻辑是什么？", "不用保存到 Wiki", "how do I update the wiki?"):
        context.messages = [Message("user", text, id="m2")]
        result = asyncio.run(tool.execute({"trigger_kind":"conversation_correction",
                                           "operations_json": json.dumps([op])},context))
        assert result.error and not wiki.list_proposals()["proposals"]
    assert not EvidenceStore.load(workdir=str(tmp_path))
    added = _stage(tool, op, tmp_path)
    assert not added.error and added.metadata["status"] == "pending_review"
    assert len(wiki.get_page(page["page_id"])["claims"]) == 1


def test_short_confirmation_is_not_authority_from_an_old_turn():
    from plugins.paper_research_workflow.wiki.external_sources import has_save_prompt

    request = Message("assistant", "要将这条结论写入 Wiki 吗？")
    yes = Message("user", "好")
    assert has_save_prompt([request, yes])
    assert not has_save_prompt([request, Message("user", "不用"), Message("assistant", "继续看下一份吗？"), yes])
    assert not has_save_prompt([Message("assistant", "已写入 Wiki。"), yes])


def test_cleanup_honors_file_evidence_bookmark(tmp_path, monkeypatch):
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    (tmp_path / "notes.csv").write_text("label,value\nAlpha,first\nBeta,second\n", encoding="utf-8")
    wiki = paper_wiki_module().PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    page = _page(wiki, allow_files=False)
    op = {**_operation(page, path="notes.csv", locator="L2", quote="Alpha | first"),"statement":"Alpha was first."}
    result = _stage(_tool(wiki), op, tmp_path)
    assert not result.error, result.output
    other, = [r.evidence_id for r in EvidenceStore.load(workdir=str(tmp_path)) if "Beta" in r.content]
    EvidenceStore.bookmark(other, saved=True, workdir=str(tmp_path))
    assert wiki.cleanup_file_evidence(quota_bytes=0)["deleted_evidence"] == 0
    assert EvidenceStore.delete_many([other],workdir=str(tmp_path),keep_bookmarks=True) == 0
    EvidenceStore.bookmark(other,saved=False,workdir=str(tmp_path))
    assert wiki.cleanup_file_evidence(quota_bytes=0)["deleted_evidence"] == 1
