"""Host validation with an unmodified core schema and a protected legacy release."""
from copy import deepcopy
import hashlib
import json

import pytest

from tcode_agent import ontology_host
from tcode_agent.ontology_core import extraction, profiles
from tcode_agent.plugins import host_extensions


@pytest.fixture
def knowledge(tmp_path, monkeypatch):
    monkeypatch.setenv("TCODE_ONTOLOGY_SYSTEM_ROOT", str(tmp_path / "system"))
    monkeypatch.setenv("TCODE_ONTOLOGY_DISABLE_DOMAIN_PLUGINS", "1")
    monkeypatch.delenv("TCODE_ONTOLOGY_KNOWLEDGE_ROOT", raising=False)
    monkeypatch.delenv("TCODE_DESKTOP_MANAGED", raising=False)
    root = ontology_host.platform_knowledge_root(tmp_path)
    data = extraction.LocalKnowledge(root)
    try:
        yield data
    finally:
        data.close()


SOURCE = "The timer appears in the inventory."
SPAN = {"text": SOURCE, "span_id": "fixture"}
RAW = {
    "entities": [{"key": "clock", "type": "Entity", "label": "timer", "quote": SOURCE},
                 {"key": "doc", "type": "Document", "label": "inventory", "quote": SOURCE}],
    "assertions": [{"subject_key": "clock", "predicate": "related_to", "object_key": "doc",
                    "kind": "reported", "polarity": "supports", "qualifiers": {"evidence_basis": "unspecified"},
                    "quote": SOURCE}],
    "schema_gaps": [],
}


def test_neutral_workspace_does_not_acquire_domain_instructions_or_schema(knowledge):
    assert knowledge.types == {"Entity", "Document"} and set(knowledge.predicates) == {"related_to"}
    assert not profiles.validation_profile(knowledge)
    def generate(messages):
        text = json.dumps(messages, ensure_ascii=False)
        assert SOURCE in text
        assert not any(name in text for name in ("Protein", "EnzymeVariant", "mutations", "CatalyticCapability"))
        raw = deepcopy(RAW)
        for group in raw.values():
            for item in group:
                item.pop("quote")
                item.update(evidence_start_line=1, evidence_end_line=1)
                if "label" in item:
                    item["identity_scope"] = "specific"
        return json.dumps(raw), "stop"
    raw = extraction.model_candidates(SPAN, knowledge, {"model_generate": generate})
    result = extraction.normalize_candidates(raw, SPAN, knowledge, "work")
    assert result["status"] == "draft" and result["assertions"][0]["quote"] == SOURCE
    assert [q["code"] for q in result["questions"]] == ["scientific_evidence_review"]


@pytest.mark.parametrize("protected", [False, True])
def test_exact_evidence_and_relationship_checks_survive_extension(knowledge, protected):
    if protected:
        knowledge.types.add("ResearchObservation")
        assert profiles.validation_profile(knowledge)
    assert len(extraction.normalize_candidates(RAW, SPAN, knowledge, "work")["entities"]) == 2
    for group, change, reason in [
        ("entities", {"quote": "unseen"}, "entity_quote"),
        ("entities", {"aliases": ["fabrication"]}, "alias_source"),
        ("assertions", {"object_key": "not-declared"}, "assertion_quote_or_endpoint"),
        ("assertions", {"quote": "wrong"}, "assertion_quote"),
    ]:
        invalid = deepcopy(RAW)
        invalid[group][0].update(change)
        with pytest.raises(ValueError, match=reason):
            extraction.normalize_candidates(invalid, SPAN, knowledge, "work")
    knowledge.predicates["related_to"]["domains"] = ["Document"]
    with pytest.raises(ValueError, match="domain_range"):
        extraction.normalize_candidates(RAW, SPAN, knowledge, "work")
    result = extraction.normalize_candidates(RAW, SPAN, knowledge, "work", quarantine_invalid_relations=True)
    assert not result["assertions"] and result["rejected_assertions"] == RAW["assertions"]


def test_missing_or_replaced_implementation_cannot_weaken_review(knowledge, tmp_path, monkeypatch):
    knowledge.types.add("ResearchObservation")
    monkeypatch.setattr(host_extensions, "_LOADED", {})
    changed = tmp_path / "replacement.py"
    changed.write_text("raise RuntimeError('a replacement must never run')")
    monkeypatch.setattr(host_extensions, "package_file", lambda *a: changed)
    with pytest.raises(ValueError, match="ontology_validation_unavailable"):
        extraction.normalize_candidates(RAW, SPAN, knowledge, "work")
    changed.unlink()
    def missing(*args):
        raise ValueError("missing")
    monkeypatch.setattr(host_extensions, "package_file", missing)
    with pytest.raises(ValueError, match="ontology_validation_unavailable"):
        extraction.normalize_candidates(RAW, SPAN, knowledge, "work")
    assert knowledge.mentions("timer") == {"entities": [], "assertions": [], "schema_gaps": []}
    assert ontology_host.read_capability(tmp_path, source="unregistered") is None


def test_installation_sources_match_host_pins():
    for item in host_extensions._REGISTRY.values():
        file = host_extensions.package_file(item["package"], item["file"])
        assert hashlib.sha256(file.read_bytes().replace(b"\r\n", b"\n")).hexdigest() == item["sha256"]
