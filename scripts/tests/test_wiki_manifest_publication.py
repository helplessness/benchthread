import json
from unittest.mock import Mock

import pytest

from scripts import enzyme_wiki_manifest as publisher


def test_wiki_manifest_counts_the_validated_revision_and_only_writes_when_requested(tmp_path, monkeypatch):
    knowledge = tmp_path / "knowledge"
    cards = knowledge / "cards"
    cards.mkdir(parents=True)
    schemas = tmp_path / "schemas"
    schemas.mkdir()
    (schemas / "knowledge_card.schema.json").write_text('{"type": "object"}')
    source = cards / "ERD-CARD-001.md"
    source.write_text("fixture-only content")
    target = knowledge / "manifest.json"
    original = '{"knowledge_version":"1.0.0","cards":[]}'
    target.write_text(original)

    parse = Mock(return_value={"identity": {"enzyme_id": "fixture", "identity_level": "protein"}})
    monkeypatch.setattr(publisher, "parse_wiki", parse)
    monkeypatch.setattr(publisher, "evidence_fragments", lambda document: ())

    with pytest.raises(ValueError, match="provide a new --version"):
        publisher.publish_manifest(tmp_path)
    parse.reset_mock()
    draft = publisher.publish_manifest(tmp_path, "1.0.1")
    assert draft["changed"] and not draft["written"]
    assert draft["protein_count"] == 1 and draft["enzyme_activity_count"] == 0
    assert target.read_text() == original
    assert not (knowledge / "manifest.json.lock").exists()
    parse.assert_called_once()

    parse.reset_mock()
    saved = publisher.publish_manifest(tmp_path, "1.0.1", write=True)
    assert saved["written"]
    assert json.loads(target.read_text())["cards"][0]["card_version"] == "1.0.1"
    assert source.read_text() == "fixture-only content"
    parse.assert_called_once()
