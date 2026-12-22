"""Synthetic K02-K04. Verify content, not just distinct filenames."""
import json
from pathlib import Path

import pytest

from tcode_agent import desktop_scope, ontology_host
from tcode_agent.evidence.store import EvidenceStore, build_evidence_record
from tcode_agent.memory.manager import MemoryManager
from tcode_agent.research.experience_store import ResearchExperienceStore
from tcode_agent.research.knowledge_search import KnowledgeSearch
from tcode_agent.runtime.workspace_registry import registry_workspace
from tcode_agent.server import auth
from tcode_agent.server.paper_wiki_loader import paper_wiki_module
from tcode_agent.skill.manager import SkillManager
from tcode_agent.skill.site_catalog import package_digest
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


def test_skills_pin_by_package_agent_user_and_source(lab):
    a = lab.owner()
    a.create("other@example.test")
    b = lab.web("other@example.test")
    path = prepare(lab, a)
    prepare(lab, b, "two")
    base = lab.root / ".tcode/site-skills"
    records = []
    for source in ("first", "second"):
        folder = base/source/"private-note"/"1"
        folder.mkdir(parents=True)
        (folder/"SKILL.md").write_text("---\nname: private-note\ndescription: labnotebook\n---\n" + source)
        records.append(dict(id="private-note", source=source, version="1", sha256=package_digest(folder),
                            agents=["build"], tenants=[a.tid], capabilities=["instructions"]))
    manifest = base / "catalog.json"
    manifest.write_text(json.dumps({"version": 1, "packages": records}))
    choices = a.get("skills?workspace_id=demo")["skills"]
    assert len(choices) == 2 and all(not item["agent_states"]["build"]["enabled"] for item in choices)
    ids = {item["source"]: item["skill_id"] for item in choices}
    route = "skills/" + ids["second"] + "/activation"
    options = dict(enabled=True, agent="build", workspace_id="demo")
    a.call(route, "PATCH", **options)
    assert not any(i["agent_states"]["build"]["enabled"] for i in b.get("skills?workspace_id=demo")["skills"])
    with signed(a), registry_workspace(path):
        info = SkillManager.get("private-note")
        assert info.content == "second" and info.skill_id == ids["second"]
        assert SkillManager.recommend(query="labnotebook", agent_name="build", workdir=str(path))
        assert not SkillManager.recommend(query="labnotebook", agent_name="wrong", workdir=str(path))
        Path(info.location).write_text("different")
        assert not SkillManager.get("private-note")
        assert not SkillManager.recommend(query="labnotebook", agent_name="build", skills=[info], workdir=str(path))
        assert not SkillManager.get(ids["first"])
        manifest.write_text("{")
        assert not SkillManager.all()
        manifest.write_text(json.dumps({"version": 1, "packages": records[:1]}))
        assert not SkillManager.get("private-note")
        a.call("skills/" + ids["first"] + "/activation", "PATCH", **options)
        assert SkillManager.get("private-note").content == "first"
        with auth._connect() as db:
            db.execute("UPDATE site_skill_choices SET package='broken'")
        assert not SkillManager.all()


def test_k04_union_live_collections_filtered_search_and_final_revoke(sites):
    api = "paper-wiki/"
    with sites(TCODE_SITE_WIKI="1") as lab:
        owner = lab.owner()
        for name in ("reader", "third"):
            owner.create(name+"@example.test")
        reader, third = lab.web("reader@example.test"), lab.web("third@example.test")
        work = prepare(lab, owner)
        prepare(lab, reader, "other")
        with signed(owner):
            db = wiki(work)
            for slug in ("visible", "hidden", "imported", "old"):
                page = db.save_page(dict(page_id=slug, title=slug, page_type="reading" if slug != "hidden" else "protein",
                                         content=slug+" sample"), actor=owner.uid,
                                    origin="researchpack_import" if slug == "imported" else "user")
                if slug == "imported":
                    db.save_page(dict(page_id=slug, title="edited", content="imported sample"), actor=owner.uid)
            db.archive_page("old", actor=owner.uid)
        c = owner.call(api+"share-collections", workspace_id="demo", name="only", page_ids=["visible"])["collection"]
        ids = []
        for target, key in [("page", "visible"), ("collection", c["collection_id"]), ("entity_type", page["page_type"])]:
            share = owner.call(api+"shares", workspace_id="demo", grantee_user_ids=[reader.uid],
                               target_type=target, target_id=key, expected_revision=c["updated_at"])["shares"][0]
            ids.append(share["share_id"])
        source = reader.get(api+"shared-sources")["sources"][0]
        assert source["grant_count"] == 3 and not source["page_ids"]
        sel = "?source_id=" + source["source_id"]
        assert third.get(api+"shared-sources")["sources"] == []
        third.get(api+"pages/visible"+sel, 404)
        marker = work / ".tcode/site-workspace.json"
        original = marker.read_bytes()
        for changed in ({"generation": 2}, {"instance": "other"}, {"user_id": reader.uid}):
            marker.write_text(json.dumps(json.loads(original) | changed))
            assert not reader.get(api+"shared-sources")["sources"]
            reader.get(api+"pages/visible"+sel, 403)
        marker.write_bytes(original)
        for name in ("hidden", "old", "imported"):
            reader.get(api+"pages/"+name+sel, 404)
        for grant in ids:
            results = reader.get(api+"pages"+sel+"&include_archived=true&limit=1")
            assert results["total"] == 1 and results["pages"][0]["page_id"] == "visible"
            page = reader.get(api+"pages/visible"+sel)
            assert page["content"] == "visible sample" and "history" not in page
            assert len(reader.get(api+"search"+sel+"&q=sample")["hits"]) == 1
            owner.call(api+"shares/"+grant+"?workspace_id=demo", "DELETE")
        assert not reader.get(api+"shared-sources")["sources"]
        for endpoint in ("pages/visible", "search", "pages"):
            reader.get(api+endpoint+sel, 404)
        assert "visible sample" not in json.dumps(reader.get(api+"search-accessible?q=sample&workspace_id=demo"))

def test_ontology_sources_change_only_current_workspace_not_schema_or_another_account(lab):
    a = lab.owner()
    a.create("researcher@lab.test")
    b = lab.web("researcher@lab.test")
    prepare(lab, a, "first")
    prepare(lab, b, "second")
    setting = "ontology/source-policy?workspace_id=demo"
    original = a.get(setting)
    assert b.get(setting) == original
    updated = b.call(setting, public=False, private=True)
    assert updated == {"public": False, "private": True, "version": original["version"] + 1}
    assert b.get(setting) == updated
    b.call(setting, status=422, public=False, private=True, user_id=a.uid)
    b.call("ontology/schema/revisions?workspace_id=demo", status=403)
    assert a.get(setting) == original
    assert b.get(setting) == updated
