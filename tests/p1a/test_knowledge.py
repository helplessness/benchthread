"""K02/K10 operate only on synthetic, offline notes and disposable files."""
import asyncio
import json
import socket
from types import SimpleNamespace

import pytest

from tcode_agent import desktop_scope, ontology_host
from tcode_agent.atomic_storage import file_transaction
from tcode_agent.evidence.store import EvidenceStore, build_evidence_record
from tcode_agent.learning.library import Library
from tcode_agent.memory.manager import MemoryManager
from tcode_agent.research.experience_store import ResearchExperienceStore as Experiences
from tcode_agent.research.knowledge_search import KnowledgeSearch
from tcode_agent.runtime.workspace_registry import registry_workspace
from tcode_agent.server import auth, workdirs
from tcode_agent.server.paper_wiki_loader import paper_wiki_module
from tcode_agent.skill.manager import SkillManager
from test_relocate import migrate, seed
from test_drafts import read, page


def offline(monkeypatch):
    calls = []
    connect = socket.socket.connect

    def guard(sock, addr):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            calls.append(sock.family)
            pytest.fail("offline fixture attempted networking")
        return connect(sock, addr)
    monkeypatch.setattr(socket.socket, "connect", guard)
    return calls


def context(path):
    return dict(tenant_id=path.parent.parent.name, user_id=path.parent.name,
                workspace_id=path.name, workdir=str(path))


def wiki_at(path):
    return paper_wiki_module().PaperWikiStore(
        library_root=path / ".tcode/plugins/paper_research_workflow/library", workdir=str(path))


def learning(path):
    return Library(SimpleNamespace(**context(path), metadata={"workspace_generation": 1}))


def skill(path):
    with registry_workspace(path):
        SkillManager.clear()
        asyncio.run(SkillManager.load(workdir=str(path), base_dirs=[".tcode/skills"]))
        info = SkillManager.get("owned-note")
        return info and info.content.strip()


def source(search, kind, identifier):
    item = search._source(kind, identifier)
    ref = search._reference(kind, identifier, "", item["content_hash"], pin=item)
    assert search.read(ref)["usable"]
    return ref


def write_all(root, path, label):
    owner = context(path)
    MemoryManager.add(label + " note", workdir=str(path))
    with file_transaction(learning(path).path):
        learning(path)._save({**learning(path).read(), "revision": 2})
    document = path / "sample.txt"
    document.write_text(label + " original")
    record = build_evidence_record(title="note", content=label + " excerpt", evidence_id="same-evidence",
        source_path=str(document), source_type="file", locator="p.7", citations=[{"page": 7}],
        workdir=str(path), defer_embedding=True)
    EvidenceStore.upsert_many([record], workdir=str(path), embed=False)
    assert record.source_path == document.name
    experience, created = Experiences.append(**owner, kind="decision", title="same", summary=label,
        occurred_at="2026-01-01T00:00:00Z", experience_key="same", evidence_ids=[record.evidence_id])
    assert created
    wiki = wiki_at(path)
    article = wiki.save_page({"title": label + " entry", "content": label + " page",
                              "page_id": "wiki-owned"}, actor=owner["user_id"])
    policy_owner = tuple(owner[k] for k in ("tenant_id", "user_id", "workspace_id"))
    ontology_host.update_ontology_source_policy(root, policy_owner, public=False, private=True)
    store = ontology_host.open_store(root, policy_owner)
    try:
        store.create_facts(actor=owner["user_id"], expected_schema_version=store.schema()["workspace_schema_version"],
            entities=[{"type": "Entity", "key": "example", "label": label + " entity"}], assertions=[])
    finally:
        store.close()
    directory = path / ".tcode/skills/owned-note"
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text("---\nname: owned-note\ndescription: local\n---\n" + label)
    search = KnowledgeSearch(**owner)
    assert skill(path) == label
    return (experience.experience_id, record.source_version, source(search, "wiki", article["page_id"]),
            source(search, "evidence", record.evidence_id))


def read_all(root, path, label, values):
    owner = context(path)
    xid, version, page_ref, evidence_ref = values
    search = KnowledgeSearch(**owner)
    assert MemoryManager.load(str(path))[0].content == label + " note"
    assert learning(path).read()["revision"] == 2
    assert Experiences.get(xid, **owner).summary == label
    assert search.read(page_ref)["content"] == label + " page"
    evidence = search.read(evidence_ref)
    assert evidence["locator"] == "p.7" and evidence["source_version"] == version
    assert evidence["original_verified"] and evidence["content"] == label + " excerpt"
    assert skill(path) == label
    subject = tuple(owner[k] for k in ("tenant_id", "user_id", "workspace_id"))
    assert ontology_host.ontology_source_policy(root, subject) == {"public": False, "private": True, "version": 1}
    store = ontology_host.open_store(root, subject)
    try:
        assert label + " entity" in json.dumps(store.query(text=label, scope="private"))
    finally:
        store.close()


def test_k02_k10_two_workspaces_and_relocation(home, desktop, monkeypatch):
    calls = offline(monkeypatch)
    with desktop() as (root, actor, _):
        with pytest.raises(desktop_scope.Unavailable):
            EvidenceStore.load()
        auth.rsi_preference(actor.tenant_id, actor.user_id, mode="observe", revision=0)
        first = seed(root, actor)
        other = workdirs.WorkspaceContext(actor.tenant_id, actor.user_id, "second")
        workdirs.create_user_workdir(str(root), "second", tenant_id=actor.tenant_id, user_id=actor.user_id)
        second = seed(root, other, sid="another")
        a, b = write_all(root, first, "alpha"), write_all(root, second, "beta")
        read_all(root, first, "alpha", a)
        read_all(root, second, "beta", b)
        with pytest.raises(ValueError):
            KnowledgeSearch(**context(second)).read(a[2])
        with pytest.raises(ValueError):
            Experiences.get(a[0], **{**context(second), "workspace_id": "demo"})
        assert Experiences.get(a[0], **context(second)) is None
    with desktop("other") as (foreign, actor2, _):
        alternate = seed(foreign, actor2)
        with pytest.raises(ValueError):
            KnowledgeSearch(**context(alternate)).read(a[3])
        assert not MemoryManager.load(str(alternate)) and not skill(alternate)
        assert auth.rsi_preference(actor2.tenant_id, actor2.user_id)["revision"] == 0
        assert EvidenceStore.get("same-evidence", workdir=str(alternate)) is None
        assert Experiences.get(a[0], **context(alternate)) is None
        with pytest.raises(ValueError):
            read_all(foreign, first, "alpha", a)
    with desktop() as (_, _, _):
        read_all(root, first, "alpha", a)
        read_all(root, second, "beta", b)
    new = home / "new"
    migrate(root, new)
    with desktop(new.name) as (_, after, _):
        assert actor == after and auth.rsi_preference(after.tenant_id, after.user_id)["mode"] == "observe"
        first, second = new / first.relative_to(root), new / second.relative_to(root)
        for path, sid, label, expected in [(first, "session", "alpha", a), (second, "another", "beta", b)]:
            read_all(new, path, label, expected)
            assert read(page(after), path.name, sid=sid)["text"] == "text " + sid
        wiki = wiki_at(first)
        wiki.save_page({"title": "v2", "content": "new body", "page_id": "wiki-owned"},
                       actor=after.user_id, expected_revision=1)
        search = KnowledgeSearch(**context(first))
        past = search.read(a[2])
        assert past["state"] == "historical" and past["content"] == "alpha page" and not past["usable"]
        (first / "sample.txt").write_text("different")
        with pytest.raises(LookupError):
            search.read(a[3])
        assert not calls
        print("K02+K10: 2 roots x same workspace id, 2 workspaces, memory/experience/evidence/wiki/"
              "ontology/learning/skill/preference/drafts. Offline connects=0, history v1 after v2, changed original denied")
