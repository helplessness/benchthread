import hashlib
import sqlite3
from types import SimpleNamespace

import pytest

from tcode_agent.server import wiki_extraction
from tcode_agent.server.paper_wiki_loader import paper_wiki_module


def test_seven_defaults_and_legacy_upgrade_preserve_workspace_data(tmp_path):
    module = paper_wiki_module()
    root = tmp_path / "library"
    reopen = lambda: module.PaperWikiStore(library_root=root, workdir=str(tmp_path))
    wiki = reopen()
    defaults = {"gene": "基因", "method": "方法", "mutation": "突变", "paper": "论文",
                "protein": "蛋白", "reading": "读物", "compound": "化合物"}
    types = lambda store: {item["type_id"]: item["display_name"] for item in store.list_entity_types(True)["types"]}
    assert types(wiki) == defaults
    with sqlite3.connect(wiki.db_path) as connection:
        connection.execute("DELETE FROM meta WHERE key='entity_types_seven_defaults'")
        connection.execute("DELETE FROM entity_types WHERE type_id='reading'")
        connection.executemany(
            "INSERT INTO entity_types(type_id,display_name,schema_json,created_at,updated_at) VALUES(?,?,?,'old','old')",
            [("concept", "概念", "{}"), ("topic", "主题", "{}"),
             ("substrate", "底物", '{"extraction":{"enabled":true}}')],
        )
    page = wiki.save_page({"page_type": "concept", "title": "Existing"}, actor="tester")
    wiki.archive_page(page["page_id"], actor="tester", expected_revision=page["revision"])
    wiki.save_entity_type("custom", "自定义", actor="tester")
    wiki = reopen()
    assert types(wiki) == {**defaults, "concept": "概念", "substrate": "底物", "custom": "自定义"}
    assert wiki.get_page(page["page_id"])["status"] == "archived"
    with pytest.raises(module.WikiConflictError, match="已退役"):
        wiki.save_entity_type("topic", "重用旧类型", actor="tester")
    wiki.delete_entity_type("reading", actor="tester")
    assert "reading" not in types(reopen())


def test_delete_type_requires_no_pages_and_works_for_approved_types(tmp_path):
    module = paper_wiki_module()
    wiki = module.PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    wiki.save_page({"page_type": "reading", "title": "Unwanted", "canonical_key": "reading:unwanted"}, actor="tester")
    with pytest.raises(module.WikiConflictError, match="页面"):
        wiki.delete_entity_type("reading", actor="tester")

    result = wiki.delete_entity_type("compound", actor="tester")
    assert "compound" not in {item["type_id"] for item in result["types"]}
    assert "paper" in {item["type_id"] for item in result["types"]}

    wiki.save_entity_type("temps", "临时类型", actor="tester")
    wiki.review_entity_type("temps", "approved", actor="tester", expected_status="pending")
    assert "temps" not in {item["type_id"] for item in wiki.delete_entity_type("temps", actor="tester")["types"]}


def test_deleted_type_is_not_reseeded_by_a_later_store(tmp_path):
    module = paper_wiki_module()
    root = tmp_path / "library"
    first = module.PaperWikiStore(library_root=root, workdir=str(tmp_path))
    first.delete_entity_type("compound", actor="tester")
    second = module.PaperWikiStore(library_root=root, workdir=str(tmp_path))
    assert "compound" not in {item["type_id"] for item in second.list_entity_types(include_all=True)["types"]}
    assert "paper" in {item["type_id"] for item in second.list_entity_types(include_all=True)["types"]}


def test_entity_type_delete_refuses_type_with_pages(tmp_path):
    module = paper_wiki_module()
    wiki = module.PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    wiki.save_page({"page_type": "compound", "title": "Stale", "canonical_key": "compound:stale"}, actor="tester")
    wiki.review_entity_type("compound", "disabled", actor="tester", expected_status="approved")
    with pytest.raises(module.WikiConflictError, match="1 个页面"):
        wiki.delete_entity_type("compound", actor="tester")


def test_type_id_accepts_uppercase_and_chinese(tmp_path):
    module = paper_wiki_module()
    wiki = module.PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    wiki.save_entity_type("ProteinX", "蛋白X", actor="tester")
    wiki.review_entity_type("ProteinX", "approved", actor="tester", expected_status="pending")
    wiki.save_entity_type("蛋白家族", "中文类型", actor="tester")
    wiki.review_entity_type("蛋白家族", "approved", actor="tester", expected_status="pending")
    wiki.save_page({"page_type": "ProteinX", "title": "Example", "canonical_key": "ProteinX:example"}, actor="tester")
    wiki.save_page({"page_type": "蛋白家族", "title": "中文条目", "canonical_key": "蛋白家族:example"}, actor="tester")
    assert {"ProteinX", "蛋白家族"} <= {
        item["type_id"] for item in wiki.list_entity_types()["types"]
    }


def test_cascade_delete_type_and_pages_through_api(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from tcode_agent.server import wiki_api

    module = paper_wiki_module()
    wiki = module.PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    concept = wiki.save_page({
        "page_type": "reading", "title": "Unwanted concept", "canonical_key": "reading:unwanted",
        "claims": [{"claim_id": "claim-1", "statement": "unwanted"}],
    }, actor="tester")
    protein = wiki.save_page({
        "page_type": "protein", "title": "Keep protein", "canonical_key": "protein:keep",
    }, actor="tester")
    calls = []

    class Shares:
        def __init__(self, *_): pass
        def purge_page_references(self, **kwargs): calls.append(("page", kwargs["page_id"]))
        def purge_type_references(self, **kwargs): calls.append(("type", kwargs["type_id"]))

    monkeypatch.setattr(wiki_api, "WikiShareStore", Shares)
    monkeypatch.setattr(
        wiki_api, "_paper_wiki_store_for_request",
        lambda *_: (wiki, SimpleNamespace(
            tenant_id="tenant", user_id="tester", workspace_id="workspace",
        )),
    )
    app = FastAPI()
    app.include_router(wiki_api.router)
    client = TestClient(app)
    endpoint = "/api/paper-wiki/entity-types/reading"

    assert client.delete(endpoint, params={"delete_pages": "true"}).status_code == 400
    assert client.delete(endpoint, params={"delete_pages": "true", "confirmation": "wrong"}).status_code == 400
    refused = client.delete(endpoint)
    assert refused.status_code == 409 and "2 个页面" not in refused.text
    def confirmed():
        item = next(t for t in wiki.list_entity_types(include_all=True)["types"] if t["type_id"] == "reading")
        return {"delete_pages": "true", "confirmation": "reading", "delete_token": item["delete_token"]}

    stale = confirmed()
    assert client.delete(endpoint, params={"delete_pages": "true", "confirmation": "reading"}).status_code == 409
    extra = wiki.save_page({"page_type": "reading", "title": "New note"}, actor="tester")
    assert client.delete(endpoint, params=stale).status_code == 409
    stale = confirmed()
    wiki.save_page_user_notes(extra["page_id"], "new note", actor="tester")
    assert client.delete(endpoint, params=stale).status_code == 409
    stale = confirmed()
    wiki.note_draft(extra["page_id"], actor="tester", content="draft")
    assert client.delete(endpoint, params=stale).status_code == 409
    stale = confirmed()
    wiki.archive_page(extra["page_id"], actor="tester")
    assert client.delete(endpoint, params=stale).status_code == 409
    assert calls == []
    assert wiki.get_page(concept["page_id"])["status"] != "archived"
    assert wiki.get_page(extra["page_id"])["status"] == "archived"
    from unittest.mock import Mock
    materialize = Mock(wraps=wiki._materialize_indexes)
    monkeypatch.setattr(wiki, "_materialize_indexes", materialize)
    result = client.delete(endpoint, params=confirmed())
    assert result.status_code == 200, result.text
    assert result.json()["deleted_pages"] == 2
    materialize.assert_called_once_with()
    assert not result.json()["cleanup_warnings"]
    assert "reading" not in {item["type_id"] for item in wiki.list_entity_types(include_all=True)["types"]}
    assert wiki.get_page(protein["page_id"])["title"] == "Keep protein"
    with pytest.raises(module.WikiNotFoundError):
        wiki.get_page(concept["page_id"])
    assert ("page", concept["page_id"]) in calls
    assert ("type", "reading") in calls


@pytest.mark.parametrize("failure", ["catalog", "vector", "restored"])
def test_type_purge_reports_committed_pages_even_if_cleanup_fails(tmp_path, monkeypatch, failure):
    import asyncio
    from unittest.mock import Mock
    from tcode_agent.server import wiki_api

    wiki = paper_wiki_module().PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    wiki.save_page({"page_type": "reading", "title": "Temporary"}, actor="tester")
    target = next(t for t in wiki.list_entity_types(True)["types"] if t["type_id"] == "reading")
    owner = SimpleNamespace(tenant_id="tenant", user_id="tester", workspace_id="workspace")
    monkeypatch.setattr(wiki_api, "_paper_wiki_store_for_request", lambda *_: (wiki, owner))
    shares = Mock()
    shares.purge_type_references.return_value = {}
    monkeypatch.setattr(wiki_api, "WikiShareStore", lambda *_: shares)
    if failure == "catalog":
        monkeypatch.setattr(wiki, "_materialize_indexes", Mock(side_effect=OSError))
    elif failure == "vector":
        monkeypatch.setattr(wiki_api, "_schedule_paper_wiki_vector_rebuild", Mock(side_effect=RuntimeError))
    else:
        shares.purge_type_references.side_effect = lambda **_: wiki.review_entity_type(
            "reading", "approved", actor="tester", expected_status="disabled",
        )
    result = asyncio.run(wiki_api.delete_entity_type(
        "reading", None, delete_pages=True, confirmation="reading", delete_token=target["delete_token"],
    ))
    assert result["deleted_pages"] == 1 and not result["failed_pages"]
    assert len(result["cleanup_warnings"]) == 1
    remaining = {t["type_id"]: t for t in wiki.list_entity_types(True)["types"]}
    if failure == "restored":
        assert result["status"] == "partial" and not result["type_deleted"]
        assert remaining["reading"]["status"] == "approved"
    else:
        assert result["status"] == "deleted" and result["type_deleted"]
        assert "reading" not in remaining


def test_type_delete_does_not_purge_late_edits(tmp_path, monkeypatch):
    import asyncio
    from tcode_agent.server import wiki_api

    wiki = paper_wiki_module().PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    page = wiki.save_page({"page_type": "reading", "title": "Draft"}, actor="tester")
    target = next(t for t in wiki.list_entity_types(include_all=True)["types"] if t["type_id"] == "reading")
    owner = SimpleNamespace(tenant_id="tenant", user_id="tester", workspace_id="workspace")
    monkeypatch.setattr(wiki_api, "_paper_wiki_store_for_request", lambda *_: (wiki, owner))
    def late_edit(**kwargs):
        wiki.save_page_user_notes(page["page_id"], "late edit", actor="tester")
    monkeypatch.setattr(wiki_api, "WikiShareStore", lambda *_: SimpleNamespace(purge_page_references=late_edit))
    result = asyncio.run(wiki_api.delete_entity_type(
        "reading", None, delete_pages=True, confirmation="reading", delete_token=target["delete_token"],
    ))
    assert result["status"] == "partial" and result["deleted_pages"] == 0
    assert wiki.get_page_user_notes(page["page_id"])["user_notes"] == "late edit"


def _payload(tmp_path, entity_kind):
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"source bytes for the extraction boundary test")
    document = {"doc_id": "paper-test", "pdf_path": str(pdf), "metadata": {"page_count": 3}}
    evidence = [{"page": 3, "locator": "Table 1", "quote": "starch 1.5"}]
    payload = {
        "schema": "tcode.paper-extraction/v1",
        "source": {
            "title": "Synthetic fixture", "sha256": hashlib.sha256(pdf.read_bytes()).hexdigest(),
            "authors": [], "journal": "Example", "year": 2026,
        },
        "paper": {"summary": "Synthetic", "sections": []},
        "entities": [
            {"kind": "protein", "id": "P", "name": "TestP", "sections": [
                {"title": "名称", "statement": "TestP", "fields": {}, "evidence": evidence},
            ]},
            {"kind": entity_kind, "id": "X", "name": "starch", "sections": [
                {"title": "底物", "statement": "淀粉被测试。", "fields": {}, "evidence": evidence},
            ]},
        ],
        "records": [],
    }
    library = SimpleNamespace(ingest_pdf=lambda *args, **kwargs: {"record": document})
    return pdf, payload, library


def test_extraction_rejects_disabled_kind_and_allows_custom_substrate(tmp_path, monkeypatch):
    module = paper_wiki_module()
    wiki = module.PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    wiki.review_entity_type("compound", "disabled", actor="tester", expected_status="approved")
    wiki.save_entity_type("substrate", "底物", actor="tester")
    wiki.review_entity_type("substrate", "approved", actor="tester", expected_status="pending")
    pdf, payload, library = _payload(tmp_path, "substrate")
    monkeypatch.setattr(
        wiki_extraction, "paper_library_module",
        lambda: SimpleNamespace(PaperLibraryStore=lambda **kw: library),
    )
    prepared = wiki_extraction.prepare_extraction(wiki, pdf, payload, actor="tester")
    kinds = {operation["page"]["page_type"] for operation in prepared["operations"]}
    assert kinds == {"paper", "protein", "substrate"}

    _, blocked, _ = _payload(tmp_path, "compound")
    with pytest.raises(ValueError, match="未启用"):
        wiki_extraction.prepare_extraction(wiki, pdf, blocked, actor="tester")


def test_stale_proposal_cannot_create_page_of_deleted_type(tmp_path):
    module = paper_wiki_module()
    wiki = module.PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))
    proposal = wiki.stage_proposal(
        operations=[{"type": "upsert_page", "page": {
            "page_type": "reading", "title": "Unwanted", "canonical_key": "reading:unwanted",
        }}],
        trigger_kind="manual", trigger_doc_ids=[], created_by="tester", require_evidence=False,
    )
    wiki.delete_entity_type("reading", actor="tester")
    selection = {"operations": [{
        "operation_index": 0, "include_operation": True, "include_page_fields": True,
        "accepted_claim_change_ids": [],
    }]}
    with pytest.raises(module.WikiValidationError, match="未启用"):
        wiki.approve_and_apply_proposal(
            proposal["proposal_id"], actor="tester", expected_hash=proposal["proposal_hash"],
            selection=selection,
        )
