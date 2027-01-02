"""Synthetic K02-K04. Verify content, not just distinct filenames."""
import json

import pytest

from tcode_agent import desktop_scope, ontology_host
from tcode_agent.evidence.store import EvidenceStore, build_evidence_record
from tcode_agent.memory.manager import MemoryManager
from tcode_agent.research.experience_store import ResearchExperienceStore
from tcode_agent.research.knowledge_search import KnowledgeSearch
from tcode_agent.server.paper_wiki_loader import paper_wiki_module
from test_site_workflows import prepare, signed


def wiki(path):
    return paper_wiki_module().PaperWikiStore(
        library_root=path / ".tcode/plugins/paper_research_workflow/library", workdir=str(path),
        vector_search_enabled=False)


def context(path):
    return dict(user_id=path.parent.name, tenant_id=path.parent.parent.name, workspace_id=path.name, workdir=str(path))


def seed(root, work, label):
    owner = context(work)
    MemoryManager.add(label + " private note", workdir=str(work))
    doc = work/"note.txt"
    doc.write_text(label)
    record = build_evidence_record(title="note", content=label + " excerpt", evidence_id="evidence-one",
        source_path=str(doc), source_type="file", locator="p.1", citations=[{"page": 1}],
        workdir=str(work), defer_embedding=True)
    EvidenceStore.upsert_many([record], workdir=str(work), embed=False)
    xp, created = ResearchExperienceStore.append(**owner, kind="decision", title="same", summary=label,
        occurred_at="2026-01-01T00:00:00Z", experience_key="same", evidence_ids=[record.evidence_id])
    assert created
    page = wiki(work).save_page({"page_id": "page-one", "title": label, "content": label + " page"},
                                actor=owner["user_id"])
    key = owner["tenant_id"], owner["user_id"], owner["workspace_id"]
    ontology_host.update_ontology_source_policy(root, key, public=False, private=True)
    store = ontology_host.open_store(root, key)
    try:
        store.create_facts(actor=owner["user_id"], expected_schema_version=store.schema()["workspace_schema_version"],
            entities=[{"type": "Entity", "key": "sample", "label": label + " entity"}], assertions=[])
    finally:
        store.close()
    search = KnowledgeSearch(**owner)
    refs = []
    for kind, name in [("wiki", page["page_id"]), ("evidence", record.evidence_id)]:
        item = search._source(kind, name)
        refs.append(search._reference(kind, name, "", item["content_hash"], pin=item))
    return xp.experience_id, refs


def inspect(root, work, label, expected):
    xid, refs = expected
    assert MemoryManager.load(str(work))[0].content == label + " private note"
    assert ResearchExperienceStore.get(xid, **context(work)).summary == label
    search = KnowledgeSearch(**context(work))
    assert search.read(refs[0])["content"] == label + " page"
    item = search.read(refs[1])
    assert item["original_verified"] and item["content"] == label + " excerpt"
    key = work.parent.parent.name, work.parent.name, work.name
    store = ontology_host.open_store(root, key)
    try:
        assert label+" entity" in json.dumps(store.query(text=label, scope="private"))
    finally:
        store.close()


def test_k03_personal_assets_are_not_administrator_or_team_assets(lab):
    first = lab.owner()
    first.create("second@example.test")
    second = lab.web("second@example.test")
    records = []
    for user, label in [(first, "amethyst"), (second, "birch")]:
        path = prepare(lab, user, label)
        with signed(user):
            values = seed(lab.root, path, label)
            inspect(lab.root, path, label, values)
        records.append((user, path, label, values))
    for i, (user, path, label, values) in enumerate(records):
        _, other, _, other_values = records[1-i]
        with signed(user):
            inspect(lab.root, path, label, values)
            with pytest.raises(desktop_scope.Unavailable):
                MemoryManager.load(str(other))
            with pytest.raises(desktop_scope.Unavailable):
                ResearchExperienceStore.get(other_values[0], **context(other))
            with pytest.raises(desktop_scope.Unavailable):
                ontology_host.private_root(lab.root, (other.parent.parent.name, other.parent.name, other.name))
            with pytest.raises(desktop_scope.Unavailable):
                EvidenceStore.get("evidence-one", workdir=str(other))
    with pytest.raises(desktop_scope.Unavailable):
        MemoryManager.load(str(path))
