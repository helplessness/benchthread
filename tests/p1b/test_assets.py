"""Synthetic K02-K04. Verify content, not just distinct filenames."""
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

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


def test_explicit_personal_experience_cannot_bridge_projects_packs_or_stale_sources(lab):
    user = lab.owner()
    work = prepare(lab, user, "testxp")
    with signed(user):
        owner = context(work)
        def note(name, **fields):
            return ResearchExperienceStore.append(**owner, kind="decision", title="ORBIT",
                summary=name, occurred_at="2026-01-01T00:00:00Z", experience_key=name, **fields)[0]

        live = note("ORBIT-NOTE")
        note("ORBIT-PACK", origin_pack_ids=["pack"])
        note("ORBIT-IMPORTED", provenance="imported")
        note("ORBIT-SESSION", source_activity_ids=["event"])
        note("ORBIT-TOPIC", source_research_ids=["other"], routing_state="resolved")
        note("ORBIT-LIMITED", summary_state="incomplete")
        search = KnowledgeSearch(**owner, personal_notes=True)
        item, = search.search("ORBIT 个人研究经验 核对记录")["items"]
        assert item["kind"] == "个人研究经验" and "ORBIT-NOTE" in item["snippet"]
        assert search.read(item["reference"])["status"] == "active"
        resolve = dict(kind="knowledge", workspace_id=work.name, id=item["reference"])
        assert user.call("evidence/resolve", **resolve)["state"] == "available"
        ordinary = KnowledgeSearch(**owner)
        assert not ordinary.search("ORBIT")["items"]
        with pytest.raises(LookupError):
            ordinary.read(item["reference"])
        note("ORBIT-NOTE", state="removed", expected_revision=live.revision)
        with pytest.raises(LookupError):
            search.read(item["reference"])
        assert not search.search("ORBIT")["items"]
        assert user.call("evidence/resolve", **resolve) == {"state":"missing"}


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
    assert not any(item["invocable"] for item in choices)
    ids = {item["source"]: item["skill_id"] for item in choices}
    route = "skills/" + ids["second"] + "/activation"
    options = dict(enabled=True, agent="build", workspace_id="demo")
    a.call(route, "PATCH", **options)
    assert [i["skill_id"] for i in a.get("skills?workspace_id=demo")["skills"] if i["invocable"]] == [ids["second"]]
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


@pytest.mark.parametrize("change", ["revoke", "remove_member"])
def test_inflight_shared_page_cannot_outlive_its_grant_or_reader(sites, monkeypatch, change):
    """K03/K04: the bytes have been read, but have not reached the browser."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from tcode_agent.server import site_wiki

    with sites(TCODE_SITE_WIKI="1") as lab:
        owner = lab.owner()
        owner.create("reader@example.test")
        reader = lab.web("reader@example.test")
        work = prepare(lab, owner)
        api = "paper-wiki/"
        grants = {}
        for name in ("revocable", "retained"):
            with signed(owner):
                wiki(work).save_page(dict(page_id=name, title=name, content=name + " sample"), actor=owner.uid)
            grants[name] = owner.call(api + "shares", workspace_id="demo", grantee_user_ids=[reader.uid],
                                      target_type="page", target_id=name)["shares"][0]["share_id"]
        scope = reader.get(api + "shared-sources")["sources"][0]
        page = api + "pages/revocable?source_id=" + scope["source_id"]
        entered, release = Event(), Event()
        original = site_wiki.read

        def paused(*args, **kwargs):
            result = original(*args, **kwargs)
            assert result["content"] == "revocable sample"
            entered.set()
            assert release.wait(10)
            return result

        with monkeypatch.context() as m, ThreadPoolExecutor(1) as pool:
            m.setattr(site_wiki, "read", paused)
            response = pool.submit(reader.client.get, "/api/" + page, headers=reader.headers)
            try:
                assert entered.wait(10)
                if change == "revoke":
                    owner.call(api + "shares/" + grants["revocable"] + "?workspace_id=demo", "DELETE")
                else:
                    owner.call(f"tenants/{owner.tid}/members/{reader.uid}", "DELETE")
            finally:
                release.set()
            late = response.result(timeout=10)
        assert late.status_code == (409 if change == "revoke" else 401)
        assert b"revocable sample" not in late.content
        if change == "revoke":
            for browser in (reader, lab.web("reader@example.test")):
                browser.get(page, 404)
                assert browser.get(page.replace("revocable", "retained"))["content"] == "retained sample"
        else:
            reader.get("auth/me", 401)
        with signed(owner):
            assert wiki(work).get_page("revocable")["content"] == "revocable sample"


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
    b.call(setting, status=409, public=True, private=False, expected_version=original["version"])
    assert b.get(setting) == updated
    assert b.call(setting, public=False, private=False, expected_version=updated["version"]) == {
        "public": False, "private": False, "version": updated["version"] + 1,
    }
    assert a.get(setting) == original


def test_ontology_cold_readers_only_observe_a_published_bundle(tmp_path, monkeypatch):
    from tcode_agent.ontology_core.system_admin import active

    monkeypatch.delenv("TCODE_ONTOLOGY_KNOWLEDGE_ROOT", raising=False)
    monkeypatch.setenv("TCODE_ONTOLOGY_SYSTEM_ROOT", str(tmp_path / "shared"))
    monkeypatch.setenv("TCODE_ONTOLOGY_DISABLE_DOMAIN_PLUGINS", "1")
    gate = Barrier(8)

    def open_first(_):
        gate.wait(timeout=10)
        root = ontology_host.platform_knowledge_root(tmp_path)
        return root, active(root)[1]["bundle_digest"]

    with ThreadPoolExecutor(8) as pool:
        readers = list(pool.map(open_first, range(gate.parties)))
    assert len(set(readers)) == 1
    root, _ = readers[0]
    manifest = root / "entity_manifest.json"
    published = manifest.read_bytes()
    # An older generic seed must not replace a published revision if it is absent.
    (root / "public/releases/generic-v1/entities.sqlite").unlink()
    ontology_host.platform_knowledge_root(tmp_path)
    assert manifest.read_bytes() == published


def test_policy_writer_serializes_two_clients_on_one_revision(tmp_path, monkeypatch):
    monkeypatch.setenv("TCODE_ONTOLOGY_PRIVATE_ROOT", str(tmp_path / "private"))
    owner = ("lab", "alice", "work")
    gate = Barrier(2)

    def save(public):
        gate.wait(timeout=5)
        try:
            return ontology_host.update_ontology_source_policy(
                tmp_path, owner, public=public, private=not public, expected_version=0)
        except ontology_host.SourcePolicyConflict:
            return None

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(save, [True, False]))
    assert results.count(None) == 1
    winner = next(r for r in results if r is not None)
    assert winner["version"] == 1 and ontology_host.ontology_source_policy(tmp_path, owner) == winner
    assert ontology_host.ontology_source_policy(tmp_path, ("lab", "bob", "work"))["version"] == 0


def test_policy_guard_preserves_unreadable_policy_and_prevents_failed_replacement(tmp_path, monkeypatch):
    monkeypatch.setenv("TCODE_ONTOLOGY_PRIVATE_ROOT", str(tmp_path / "private"))
    owner = ("lab", "alice", "work")
    root, _ = ontology_host.private_root(tmp_path, owner)
    root.mkdir(parents=True, exist_ok=True)
    policy = root / "source-policy.json"
    policy.write_text('{"public":false,')
    with pytest.raises(ValueError):
        ontology_host.update_ontology_source_policy(tmp_path, owner, public=True, private=True)
    assert policy.read_text() == '{"public":false,'
    policy.write_text('{"public":false,"private":true,"version":3}')
    with monkeypatch.context() as patch:
        def fail(*args):
            raise OSError("interrupted publish")
        patch.setattr("os.replace", fail)
        with pytest.raises(OSError, match="interrupted publish"):
            ontology_host.update_ontology_source_policy(tmp_path, owner, public=True, private=False, expected_version=3)
    assert ontology_host.ontology_source_policy(tmp_path, owner) == {"public": False, "private": True, "version": 3}


def test_registered_site_snapshot_can_only_read_its_private_project(runner, lab):
    import asyncio
    from tcode_agent.runtime.sandbox.execution_scope import scope_path
    from tcode_agent.server import site_history
    from tcode_agent.skill.tool import SkillTool
    from tcode_agent.tools.base import ToolContext
    from tcode_agent.tools.builtin.evidence_search import EvidenceSearchTool
    from tcode_agent.tools.builtin.knowledge_search import KnowledgeSearchTool
    from tcode_agent.tools.builtin.memory_read import MemoryReadTool
    from tcode_agent.tools.builtin.ontology_query import OntologyQueryTool
    from tcode_agent.workspace.manager import AgentWorkspaceManager

    a = lab.owner()
    a.create("other@example.test")
    b = lab.web("other@example.test")
    for web, sid in ((a, "one"), (b, "two")):
        web.call("workdirs", name="demo")
        web.call("sessions/bootstrap", workdir_name="demo", session_id=sid, agent_name="build")
    root = lab.root / "workdirs" / a.tid / a.uid / "demo"
    base = lab.root / ".tcode/site-skills"
    package = base / "lab" / "review" / "2"
    package.mkdir(parents=True)
    (package / "SKILL.md").write_text("---\nname: review\nversion: '2'\ndescription: check\n---\nPRIVATE-INSTRUCTION")
    (package / "extra.txt").write_text("EXTRA-CONTENT")
    spec = dict(id="review", source="lab", version="2", sha256=package_digest(package), agents=["build"],
                tenants=[a.tid], capabilities=["instructions"])
    (base / "catalog.json").write_text(json.dumps({"version": 1, "packages": [spec]}))
    info, = a.get("skills?workspace_id=demo")["skills"]
    assert info["invocable"]
    route = "skills/" + info["skill_id"] + "/activation"
    a.call(route, "PATCH", agent="build", enabled=True, workspace_id="demo")

    with signed(a):
        seed(lab.root, root, "PINE")
        ws = AgentWorkspaceManager.create(control_workdir=str(root), task_id="one", session_id="one",
                                          kind="main-agent", strategy="snapshot")
    snapshot = Path(ws.execution_workdir)
    assert root != snapshot
    extra = {**context(root), "workdir": str(snapshot), "control_workdir": str(root.parent)}
    ctx = ToolContext(session_id="one", message_id="m", agent="build", abort=None, extra=extra)
    def call(tool, **args):
        with registry_workspace(snapshot):
            return asyncio.run(tool.execute(args, ctx))

    with signed(a):
        assert asyncio.run(site_history.personal_read_root(ctx)) == str(root)
        from types import SimpleNamespace
        from tcode_agent.prompt.builder import ProjectPromptAssembler
        from tcode_agent.session.manager import SessionManager
        agent = SimpleNamespace(workdir=str(snapshot), session_id="one", agent_info=SimpleNamespace(mode="primary"),
                                _existing_session=asyncio.run(SessionManager.get("one")))
        prompt = ProjectPromptAssembler(agent)
        assert "PINE" in str(prompt.build_memory_sections("PINE"))
        hint = call(SkillTool(), name="human friendly label")
        assert "review" in hint.error and "PRIVATE-INSTRUCTION" not in hint.error and not hint.output
        result = call(SkillTool(), name="review")
        assert not result.error and "PRIVATE-INSTRUCTION" in result.output
        assert "extra.txt" not in result.output and str(lab.root) not in str(result.metadata) + result.output
        assert not list(snapshot.rglob("SKILL.md")) and not list(snapshot.rglob("extra.txt"))
        assert "PINE" in call(MemoryReadTool(), scope="global", query="PINE", level="l2").output
        combined = json.loads(call(OntologyQueryTool(), scope="private", text="PINE 缺失属性").output)
        assert not combined["candidates"] and not combined["facts"]
        assert "original entity name" in combined["message"] and "filters unchanged" in combined["message"]
        match = json.loads(call(OntologyQueryTool(), scope="private", text="PINE").output)
        [entity] = match["candidates"]
        assert entity["label"] == "PINE entity" and not match["facts"]
        selected = json.loads(call(OntologyQueryTool(), scope="private", entity_id=entity["id"]).output)
        assert not selected["facts"] and "no recorded assertions" in selected["message"]
        missing = json.loads(call(OntologyQueryTool(), scope="private", entity_id="absent").output)
        assert not missing["candidates"] and "without entity_id" in missing["message"]
        evidence = call(EvidenceSearchTool(), query="PINE")
        assert not evidence.error and "PINE excerpt" in evidence.output
        assert str(lab.root) not in evidence.output
        assert "PINE" in call(KnowledgeSearchTool(), question="PINE").output
        assert ctx.extra["workdir"] == str(snapshot)
        for bad in (root, root / ".tcode", snapshot.parent):
            ctx.extra["workdir"] = str(bad)
            assert call(SkillTool(), name="review").error
        ctx.extra["workdir"] = str(snapshot)
        ctx.session_id = "two"
        assert call(SkillTool(), name="review").error
        ctx.session_id = "one"
    with signed(b):
        assert call(SkillTool(), name="review").error
        assert "review" not in call(SkillTool(), name="human friendly label").error
        assert not prompt.build_memory_sections("PINE")
        assert call(EvidenceSearchTool(), query="PINE").error
        assert call(MemoryReadTool(), scope="global", query="PINE", level="l2").error
    with signed(a):
        (package / "extra.txt").write_text("changed")
        assert call(SkillTool(), name="review").error
        grant = scope_path(root, "one")
        grant.write_text(json.dumps({**json.loads(grant.read_text()), "active": False}))
        assert not prompt.build_memory_sections("PINE")
        assert call(EvidenceSearchTool(), query="PINE").error
        with pytest.raises(ValueError, match="无法读取"):
            asyncio.run(site_history.personal_read_root(ctx))


def test_project_readers_only_select_admitted_schemas_for_this_explicit_turn():
    from types import SimpleNamespace
    from tcode_agent.context.tool_router import ToolDefinitionRouter
    router = ToolDefinitionRouter(enabled=True, minimum_tools=1, budget_tokens=1)
    admitted = [SimpleNamespace(name=k, provider_id='tcode.builtin', parameters={}, description='') for k in (
        "read", "capability_catalog", "exec", "memory_read", "memory_write",
        "knowledge_search", "ontology_query", "evidence_search", "evidence_write")]
    def readers(goal, tools=admitted):
        return router.project_readers(tools, [SimpleNamespace(role="user", content=goal)])
    goal = "请查阅我的个人记忆、已有经验、原始证据、知识库和私有本体。"
    selected = readers(goal)
    assert set(selected) == {"ontology_query", "knowledge_search", "memory_read", "evidence_search"}
    assert set(readers(goal, admitted[:5])) == {"memory_read"}
    assert not readers("不用工具，给我一段介绍个人记忆和本体的文字")
    assert not readers("Please do not search my knowledge base")
    assert not readers("核对本机任务的文件数量")
    assert not readers("继续此任务。")
    assert not readers(goal, [SimpleNamespace(name="knowledge_search", provider_id="plugin:other")])
    assert not router.project_readers(admitted, [SimpleNamespace(role="user", content=goal),
                                                 SimpleNamespace(role="user", content="继续此任务。")])
    assert readers("Look up my private ontology") == ["ontology_query"]
    assert readers("帮我核对知识库里上次的记录") == ["knowledge_search"]
    assert not router.project_readers(admitted, [SimpleNamespace(role="tool", content=goal)])
    filtered = router.route(admitted, messages=[], goal=goal, activated_tool_ids=selected)
    assert set(selected) <= {t.name for t in filtered.tools}
    assert not set(selected) & {"memory_write", "evidence_write", "exec"}
