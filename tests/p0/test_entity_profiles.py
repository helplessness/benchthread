"""Approved local profiles, a real Wiki database, and generated single-page PDFs."""
import hashlib

import pytest
from pypdf import PdfWriter

from tcode_agent.evidence.entity_profiles import EntityTypes, entity_label, evidence_profile
from tcode_agent.evidence.store import EvidenceRecord, _detect_conflicts
from tcode_agent.server.paper_wiki_loader import paper_wiki_module
from tcode_agent.server.wiki_extraction import SCHEMA, prepare_extraction


@pytest.fixture
def wiki(tmp_path):
    return paper_wiki_module().PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))


def register(wiki, kind, identity):
    wiki.save_entity_type(kind, kind, actor="owner")
    wiki.review_entity_type(kind, "approved", actor="owner", expected_status="pending")
    wiki.save_entity_extraction(kind, {"identity": identity}, actor="owner")
    wiki.save_entity_extraction(kind, {"description": "Updated without changing bindings"}, actor="owner")


def pages(wiki, doc, entities):
    path = wiki.workdir / (doc + ".pdf")
    writer = PdfWriter()
    writer.add_blank_page(width=300, height=300)
    writer.add_metadata({"/Title": doc})
    writer.write(path)
    data = {"schema": SCHEMA, "source": {"title": doc, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()},
            "entities": entities}
    return [op["page"] for op in prepare_extraction(wiki, path, data, actor="owner")["operations"]]


def test_custom_namespaces_and_parent_scoped_versions(wiki, monkeypatch):
    # The minimal wheel omits the table parser. A generated blank page has no tables.
    from importlib.util import find_spec
    if find_spec("pdfplumber") is None:
        from tcode_agent.server.paper_library_loader import paper_library_module
        monkeypatch.setattr(paper_library_module().PaperLibraryStore, "_extract_tables_payload", lambda *a: {})

    register(wiki, "software", {"aliases": ["package"], "namespaces": ["pkg"]})
    register(wiki, "release", {"parent_scoped": True, "reference_required": True, "parent_names": ["current"]})
    rows = [
        {"id": "a", "kind": "package", "name": "Timer", "identifiers": {"pkg": "CLOCK-01"}},
        {"id": "b", "kind": "release", "name": "current", "parent": "a", "reference": "doc"},
        {"id": "c", "kind": "release", "name": "v1", "parent": "a", "reference": "tag-1"},
    ]
    first = pages(wiki, "one", rows)
    rows[0]["name"] = "Clock"
    other = pages(wiki, "two", rows)
    assert [p["page_type"] for p in first] == ["paper", "software", "release"]
    assert first[0]["canonical_key"] != other[0]["canonical_key"]
    assert first[1]["canonical_key"] == other[1]["canonical_key"]
    # A stable parent identifier alone does not establish cross-document child identity.
    assert first[2]["canonical_key"] != other[2]["canonical_key"]
    assert first[2]["title"] == "Timer v1" and other[2]["title"] == "Clock v1"
    rows[0]["identifiers"] = {"unapproved": "CLOCK-01"}
    assert pages(wiki, "three", rows)[1]["canonical_key"] != first[1]["canonical_key"]
    wiki.review_entity_type("software", "disabled", actor="owner", expected_status="approved")
    with pytest.raises(ValueError, match="未启用"):
        pages(wiki, "four", rows)


def test_historical_identity_and_workspace_override(wiki):
    types = EntityTypes(wiki.list_entity_types()["types"])
    assert types.resolve("enzyme") == "protein" and types.resolve("variant") == "mutation"
    assert not types.standalone("mutation", "WT", {"reference": "page"})
    expected = hashlib.sha256(b"protein\0identifier\0uniprot:test1").hexdigest()[:32]
    key = paper_wiki_module().identity.entity_key("protein", "label", doc_id="doc", identifier="uniprot:test1")
    assert key == "protein:entity:" + expected
    register(wiki, "variant", {"namespaces": ["pkg"]})
    assert EntityTypes(wiki.list_entity_types()["types"]).resolve("variant") == "variant"
    with pytest.raises(paper_wiki_module().WikiValidationError):
        wiki.save_entity_extraction("variant", {"identity": {"namespaces": ["unsafe.*"]}}, actor="owner")
    register(wiki, "tool", {"aliases": ["pkg"]})
    register(wiki, "dependency", {"aliases": ["pkg"]})
    with pytest.raises(ValueError, match="多个"):
        EntityTypes(wiki.list_entity_types()["types"]).resolve("pkg")


def test_domain_hints_require_a_profile_and_never_change_evidence():
    record = EvidenceRecord("one", "note", "note", "Yield increased", entities=["yield"])
    other = EvidenceRecord("two", "note", "note", "Yield decreased", entities=["yield"])
    assert entity_label("yield", evidence_profile(record)[1]) == "entity"
    assert not _detect_conflicts([record, other])
    record.metadata["entity_profile"] = "paper-research-workflow"
    assert entity_label("yield", evidence_profile(record)[1]) == "metric"
    assert not _detect_conflicts([record, other])
    other.kind = "paper_kinetic_metric"
    assert len(_detect_conflicts([record, other])) == 1
    assert record.content == "Yield increased" and record.status == "active"
