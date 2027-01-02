"""Real Desktop stores for the sidebar regression. Never use a personal profile."""
import asyncio
import json
import os
from pathlib import Path
import re
import shutil
import sys
from types import SimpleNamespace
from uuid import uuid4

from tcode_agent.plugins.panel_runs import record_directory

from tcode_agent.ontology_host import open_store, platform_knowledge_root
from tcode_agent.presentation.canvas import CanvasStore, Part, canvas_block
from tcode_agent.presentation.intelligent_page import PageDocument, PageStore, page_block
from tcode_agent.presentation.research_compare import DIRECTORY, compare_block, load_result
from tcode_agent.research.experiment_store import ResearchExperimentStore
from tcode_agent.research.topic_store import ResearchTopicStore
from tcode_agent.runtime import asset_history
from tcode_agent.runtime.async_completion import record_completion_event
from tcode_agent.runtime.shared_tracker import SharedTracker
from tcode_agent.runtime.task_runtime import TaskRuntimeStore
from tcode_agent.server import workdirs
from tcode_agent.session.manager import SessionManager
from tcode_agent.workflow.drafts import WorkflowDraftStore
from tcode_agent.workspace import AgentWorkspaceManager
from tcode_agent.workspace.write_receipt import capture
from tcode_agent.workflow.manager import WorkflowRunManager
from tcode_agent.workflow.models import WorkflowStageTemplate, WorkflowTemplate

PROJECT = Path(__file__).resolve().parents[2]


def documents(folder: Path):
    # Keep filenames, order and pagination stable without reading user or release documents.
    folder.mkdir()
    fixture = Path(__file__).resolve().parent / "fixtures/sidebar-readings.json"
    for i, item in enumerate(json.loads(fixture.read_text(encoding="utf-8"))):
        title = item["title"]
        path = folder / (item["stem"] + ".md")
        excerpt = f"第 {i + 1} 篇阅读样例《{title}》，请逐节核对摘录、原文和对应位置。"
        headings = [title, *(f"{title} · 第 {n} 节" for n in range(1, 13 + i))]
        sections = "".join(f"\n## {heading}\n\n{excerpt}\n" for heading in headings[1:])
        path.write_text(f"# {title}\n\n{excerpt}\n{sections}", encoding="utf-8")
        yield path, headings, excerpt


def index_headings(span, *_):
    # Deterministic offline extraction: quote the document itself (no provider or network).
    titles = re.findall(r"^#{1,2} (.+)$", span["text"], flags=re.M)
    return {"entities": [{"key": f"doc{i}", "type": "Document", "label": title, "quote": title}
                         for i, title in enumerate(titles)], "assertions": []}


def ontology(runtime, owner, docs):
    store = open_store(runtime, tuple(owner.values()))
    try:
        store.create_facts(actor=owner["user_id"], expected_schema_version=0,
            entities=[{"key": "index", "label": "工作台使用手册", "type": "Document"}] + [
                {"key": path.stem, "label": titles[0], "type": "Document"} for path, titles, _ in docs],
            assertions=[{"subject_key": "index", "object_key": path.stem, "kind": "annotation",
                         "predicate": "related_to", "polarity": "supports", "evidence": excerpt}
                        for path, _, excerpt in docs])
        job = store.intake.submit([path for path, _, _ in docs], knowledge_root=platform_knowledge_root(runtime))
        store.intake.run(job, extractor=index_headings)
        reviews = store.list_reviews()["items"]
        if not reviews:
            raise ValueError(str(store.intake.inspect(job))[:850])
        return len(reviews)
    finally:
        store.close()


def reading_canvas(workspace, owner, session_id, docs):
    shapes, parts = [], []
    for i, (path, headings, excerpt) in enumerate(docs[:6]):
        name = f"section{i}"
        x, y = 20 + (i % 3) * 240, 24 + (i // 3) * 110
        shapes.append(f'<g id="{name}"><rect x="{x}" y="{y}" width="216" height="86" rx="10" '
                      f'fill="#e2f0ea"/><text x="{x + 12}" y="{y + 48}" font-size="14" '
                      f'fill="#18473b">{headings[0][:13]}</text></g>')
        parts.append(Part(element_id=name, label=headings[0],
                          description="\n".join([excerpt, *headings[1:], path.name])))
    svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 740 244">' + "".join(shapes) + "</svg>"
    store = CanvasStore(str(workspace), **owner)
    return canvas_block(store.create(session_id=session_id, title="工作台文档 · 阅读路线",
                                     source=svg, parts=parts, request_id="reading-route", style="manual"))


def reading_page(workspace, owner, session_id, docs):
    items = [dict(label=headings[0][:200], description=excerpt) for _, headings, excerpt in docs]
    page = PageDocument.model_validate({
        "title": "Wiki 使用指南 · 阅读进度与章节分布",
        "description": f"按标题统计 {len(items)} 篇工作台文档的一级与二级章节。",
        "sections": [
            dict(id="counts", type="chart", title="各篇文档章节数", unit="节",
                 points=[dict(**item, value=len(headings)) for item, (_, headings, _) in zip(items, docs)]),
            dict(id="guide", type="steps", title="逐篇阅读", items=items),
            dict(id="progress", type="model", title="估算每天的阅读量",
                 parameters=[dict(id="days", label="阅读周期", unit="天", min=1, max=14, step=1, value=3)],
                 outputs=[dict(label="平均每天", unit="篇", operation="ratio",
                               args=[float(len(items)), "days"], min=0, max=len(items))]),
            dict(id="extracts", type="card", title="文档摘要", items=items, hidden=True),
            dict(id="toggle", type="button", title="文档摘要", action="show", target_id="extracts"),
            dict(id="next", type="button", title="继续梳理", action="ask", prompt="把选择的章节整理为清单。"),
        ],
    })
    store = PageStore(str(workspace), **owner)
    return page_block(store.save(session_id=session_id, document=page, request_id="reading-page", style="clay"))


def comparison(workspace, session_id, docs):
    run_id = "documentation-review"
    dest = workspace / DIRECTORY / run_id
    dest.mkdir(parents=True)
    rows = [{"candidate_id": path.stem, "enzyme_name": headings[0], "evidence_scope": "wiki_prior",
             "verification_note": "核对文档修订", "score": len(headings), "knowledge_gaps": headings[1:4],
             "supports": [{"statement": excerpt, "source_refs": [path.name]}]}
            for path, headings, excerpt in docs]
    with (dest / "04_candidates.json").open("x", encoding="utf-8") as f:
        json.dump({"run_id": run_id, "enzyme_candidates": rows}, f, ensure_ascii=False)
    return compare_block(session_id, load_result(str(workspace), run_id))


def seed_reader_history(workspace, session, plugin, docs):
    """Store real excerpts without submitting any model turn or using personal files."""
    directory = record_directory(SimpleNamespace(workdir=workspace), session, plugin, {"id": "evidence"})
    for path, headings, excerpt in docs[:6]:
        identifier = str(uuid4())
        result = [{"quote": excerpt, "conclusion": headings[0], "limitation": "本地文档摘录，仅用于核对原文。"}]
        with (directory / f"{identifier}.json").open("x", encoding="utf-8") as stream:
            json.dump(dict(id=identifier, status="completed", document_name=path.name, source_run="",
                           question=f"《{headings[0]}》有哪些说明？", result=json.dumps(result, ensure_ascii=False),
                           document=excerpt), stream, ensure_ascii=False)


def tasks(workspace, session, owner, docs):
    from tcode_agent.scheduled_tasks.store import ScheduledTaskStore

    schedule = ScheduledTaskStore()
    registry = {}
    scope = dict(session_id=session, workdir=str(workspace), **owner)
    for i, (path, headings, excerpt) in enumerate(docs):
        title = headings[0]
        job = f"doc-{i:02}"
        identifier = f"INDEX-{i:02}"
        SharedTracker.upsert_issue({"id": job, "identifier": identifier, "title": title,
            "session_id": session, "state": "Done", "status": "completed", "result_summary": excerpt,
            "workspace": {**scope, "job_id": job, "transfer_state": "ready",
                          "job_ref": {"job_id": job, "workdir": str(workspace)}}},
            workdir=str(workspace))
        TaskRuntimeStore.record_event(runtime_id=job, runtime_kind="mcp_job",
            status="completed", session_id=session, external_id=job, title=title, workdir=str(workspace),
            metadata={**owner, "external_refs": {"job_id": job}, "result_summary": excerpt})
        run = AgentWorkspaceManager.create(control_workdir=workspace, task_id=job, session_id=session,
            strategy="protein_run", agent_name="build", task_contract={"goal": title})
        result = Path(run.outputs_dir) / path.name
        assert result.resolve().is_relative_to(workspace)
        result.write_bytes(path.read_bytes())
        AgentWorkspaceManager.finalize(run, outcome="completed")
        if i > 0:  # first document intentionally lacks a broker entry
            registry[job] = dict(owner=owner, workdir=str(result.parent), tool="document_check",
                                 workspace={**scope, "issue_identifier": identifier}, status="completed",
                                 expected_artifacts=[path.name])
        SharedTracker.create_review({
            "id": f"read-{i}", "identifier": f"READ-{i:02}", "tool_server": "manual",
            "tool_name": "document_check", "reason": title, "tool_args": {"document": path.name},
            "review_data": {**scope, "workspace": scope, "summary": excerpt},
        }, workdir=str(workspace))
        # No due date and immediately paused. These entries must never dispatch a task.
        task = schedule.create_task({"name": title, "instruction": excerpt, "source_session_id": session,
                                     "schedule_type": "daily", "schedule": {"time": "10:00"},
                                     "next_run_at": None, "workdir": str(workspace)}, **owner)
        # Record the local document read as history, without launching a scheduler or model.
        claim = schedule.claim_now(task["id"], tenant_id=owner["tenant_id"], user_id=owner["user_id"])
        schedule.finish_run(claim["run_id"], run_status="succeeded", output=excerpt)
        schedule.set_status(task["id"], "paused", tenant_id=owner["tenant_id"], user_id=owner["user_id"])
    return registry


def study(workspace, session, owner, docs):
    scope = dict(workdir=str(workspace), **owner)
    name = "工作台文档与证据回溯"
    project, _ = ResearchTopicStore.ensure_project(**scope, title=name,
        description="核对用户从侧栏入口找到说明、查看记录与返回上级的路径。\n" +
                    "\n".join(f"{p.name}：{t[0]}" for p, t, _ in docs))
    h = ResearchExperimentStore.create_hypothesis(**scope, research_id=project.research_id,
        statement="文档和面板之间的对应关系可以逐条复核。", test_plan="从每个目录项进入详情并回到同一位置。")
    ResearchExperimentStore.set_hypothesis_status(h.hypothesis_id, "approved", **scope)
    for path, headings, excerpt in docs:
        ResearchExperimentStore.create_experiment(**scope, research_id=project.research_id,
            hypothesis_id=h.hypothesis_id, title=headings[0], reason=excerpt)
    stages = [WorkflowStageTemplate(stage_id=f"review_{i}", label=headings[0],
        owner="build", call_type="agent", description=excerpt,
        depends_on=[f"review_{i - 1}"] if i else [], review_gate=i == 1,
        input_contract={"required": [path.name]}, expected_artifacts=[f"reading/{path.stem}/notes.md"],
        success_checks=headings[1:5]) for i, (path, headings, excerpt) in enumerate(docs[:5])]
    template = WorkflowTemplate(template_key="reading-review", display_name=name, domain="research", stages=stages)
    WorkflowDraftStore.create(goal=name, template=template.to_dict(), session_id=session, model="",
                              user_id=owner["user_id"], workdir=workspace)
    WorkflowRunManager.create_run_from_template(template=template,
        session_id=session, workdir=str(workspace), metadata={**owner, "auto_continue": False})
    return project.research_id


async def seed(root):
    runtime = root / "runtime"
    if not (root.name.startswith("tcode-isolated-") and
            json.loads((root / "test-instance.json").read_text())["isolated"] is True and
            not (runtime / ".tcode/sessions.sqlite").exists() and
            Path.home().resolve() == root / "home" and os.environ.get("TCODE_DESKTOP_TEST_INSTANCE") == "1"):
        raise ValueError("Only disposable Desktop profiles are accepted")
    from tcode_agent.maintenance.runtime import running
    from tcode_agent.server import desktop_identity
    from tcode_agent.server.desktop_launcher import configure_environment
    configure_environment(Path(__file__).resolve().parents[2], runtime, None)
    with running(runtime, desktop=lambda owner, _: desktop_identity.prepare(owner)) as owner:
        tenant, user = desktop_identity.verify(owner)
        os.environ.update(TCODE_DEFAULT_USER_ID=user, TCODE_DEFAULT_TENANT_ID=tenant)
        return await populate(runtime)


async def populate(runtime):
    entry = workdirs.create_user_workdir(str(runtime), workdirs.default_workspace_id())
    workspace = Path(entry["path"]).resolve()
    if not workspace.is_relative_to(runtime / "workdirs"):
        raise ValueError("Unexpected test workspace path")
    owner = dict(tenant_id=entry["tenant_id"], user_id=entry["owner_user_id"], workspace_id=entry["workspace_id"])
    session = await SessionManager.create(agent_name="build", workdir=str(workspace), **owner)
    session_id = session.id
    docs = list(documents(runtime / "sidebar-readings"))
    library = workspace / "阅读材料"
    library.mkdir()
    upload = workspace / "upload"
    upload.mkdir(exist_ok=True)
    # Desktop only discovers skills within the profile and its workspace.
    skill = workspace / ".tcode/skills/sidebar-reading"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: sidebar-reading\ndescription: 整理阅读材料的章节信息\n---\n列出文档中的章节标题。\n",
        encoding="utf-8",
    )
    plugin = workspace / ".tcode/plugins/evidence-assistant"
    shutil.copytree(PROJECT / "examples/plugins/evidence-assistant", plugin)
    with (workspace / ".tcode/plugins.json").open("x", encoding="utf-8") as stream:
        json.dump({"auto_discover": False, "plugins": [
            {"name": plugin.name, "path": str(plugin), "enabled": True,
             "panel_grants": ["selection.share"]}]}, stream)
    seed_reader_history(workspace, session, plugin, docs)
    # Geometry-only non-biological sample for verifying the 3D viewport offline.
    (workspace / "co2.sdf").write_text(
        "CO2\n  TCode\n\n  3  2  0  0  0  0  0  0  0  0999 V2000\n"
        "   -1.1600    0.0000    0.0000 O   0  0  0  0  0  0  0  0  0  0  0  0\n"
        "    0.0000    0.0000    0.0000 C   0  0  0  0  0  0  0  0  0  0  0  0\n"
        "    1.1600    0.0000    0.0000 O   0  0  0  0  0  0  0  0  0  0  0  0\n"
        "  1  2  2  0  0  0  0\n  2  3  2  0  0  0  0\nM  END\n$$$$\n", encoding="ascii")
    batch = asset_history.begin(workspace, session_id)
    for path, _, _ in docs:
        shutil.copyfile(path, library / path.name)
        shutil.copyfile(path, upload / path.name)
    asset_history.finish(workspace, batch)
    context = SimpleNamespace(session_id=session_id, extra={**owner, "workdir": str(workspace)})
    for path, headings, excerpt in docs[:3]:
        target = library / path.name
        revised = target.read_text(encoding="utf-8") + f"\n\n> {excerpt}\n"
        with capture(context, SimpleNamespace(host_path=target, metadata={}), revised):
            target.write_text(revised, encoding="utf-8")
        child = await SessionManager.create(parent_id=session_id, title=headings[0], workdir=str(workspace),
                                            metadata={"description": path.name}, **owner)

        def add_reading(current, title=headings[0], source=path.name, text=excerpt):
            current.add_message("user", f"请摘录《{title}》的说明。")
            current.add_message("assistant", f"摘自 {source}：\n\n{text}")
            current.title = title
            return True

        if not await SessionManager.mutate(child.id, add_reading, **owner):
            raise RuntimeError("Could not populate child session")
    reviews = ontology(runtime, owner, docs)
    # More than one page of unread receipts in an unselected child session.
    for i, (_, headings, text) in enumerate(docs[:8]):
        await record_completion_event(session_id=child.id, identifier=f"CHILD-READ-{i}",
            continuation={"status": "completed", "message": text, "result_summary": text,
                          "presentation_summary": headings[0],
                          "target_tool": "document_check", "delivery_status": "delivered"})
    project = study(workspace, session_id, owner, docs)
    registry = tasks(workspace, session_id, owner, docs)
    with (runtime.parent / "sidebar-registry.json").open("x", encoding="utf-8") as f:
        json.dump(registry, f)
    blocks = [reading_canvas(workspace, owner, session_id, docs), comparison(workspace, session_id, docs),
              reading_page(workspace, owner, session_id, docs)]
    page = blocks[-1]
    saved = PageStore(str(workspace), **owner).action(page["page_id"], session_id=session_id,
        revision_id=page["revision_id"], button_id="next", selections={"counts": 3, "guide": 1})
    saved.pop("request")
    # More than three independent results in one reply, followed by two live views.
    pages = PageStore(str(workspace), **owner)
    supplementary = []
    for path, headings, excerpt in docs[:4]:
        document = PageDocument.model_validate({
            "title": headings[0], "sections": [dict(id="intro", type="card", title=path.name, text=excerpt)],
        })
        supplementary.append(page_block(pages.save(session_id=session_id, document=document,
                                                  request_id="guide-" + path.stem, style="manual")))
    series = dict(id="chapters", type="chart", title="章节", unit="节",
                  points=[dict(label=f"第{i}篇", value=len(titles)) for i, (_, titles, _) in enumerate(docs, 1)])
    chart = {}
    for kind in ("line", "bar"):
        view = PageDocument.model_validate({"title": "各篇章节数", "sections": [dict(series, chart_type=kind)]})
        chart = pages.save(session_id=session_id, document=view, request_id="chapters-" + kind, style="manual",
                           page_id=chart.get("page_id", ""), base_revision_id=chart.get("revision_id", ""))
    estimate = PageDocument.model_validate({
        "title": "预计阅读时间",
        "sections": [dict(id="reading", type="visualize", title="调整每篇分钟数",
            html='<label>每篇分钟数<input id="minutes" type="range" min="1" max="30" value="5"></label>'
                 '<label>本地备注<input id="comment" type="text" value="仅在此处预览"></label>'
                 '<input id="extra" type="range" aria-label="隐藏参数" hidden>'
                 '<p>阅读时间 <output id="duration">计算中</output></p>',
            script=f"return {{text:{{duration:Number(values.minutes)*{len(docs)}+' 分钟'}}}};")],
    })
    views = [page_block(chart), page_block(pages.save(session_id=session_id, document=estimate,
                                                     request_id="reading-time", style="manual"))]
    await SessionManager.bind_research_project(session_id, research_id=project, mode_source="user_confirmed", **owner)

    def attach(current):
        current.title = "核对工作台文档与目录"
        current.metadata["todos"] = [{"content": headings[0], "status": ("completed", "pending", "in_progress")[i % 3]}
                                     for i, (_, headings, _) in enumerate(docs)]
        current.add_message("user", "上次选择的是哪两篇？\n\n:::tcode-reference 交互页面 · "
                            + page["title"] + "\n" + json.dumps(saved, ensure_ascii=False) + "\n:::")
        current.add_message("assistant", "目录已核对：" + docs[1][0].name, presentation="async_final",
                            metadata={"async_completion_identifier": "INDEX-01"})
        current.add_message("user", "把工作台文档按章节整理，我要对照原文。")
        current.add_message("assistant", "以下目录来自工作台的 Wiki 使用说明。", content_blocks=blocks)
        current.add_message("user", "单独看前四篇的摘要。")
        current.add_message("assistant", "这四篇的摘要如下。", content_blocks=supplementary)
        current.add_message("user", "对比各篇章节数，再试算总阅读时间。")
        current.add_message("assistant", "可以点选文档，或调整每篇所需的分钟数。", content_blocks=views)
        return True

    if not await SessionManager.mutate(session_id, attach, **owner):
        raise RuntimeError("Could not attach workspace content")
    print(json.dumps({"reviews": reviews, "documents": len(docs), "workspace": str(workspace)}))


if __name__ == "__main__":
    asyncio.run(seed(Path(sys.argv[1]).resolve()))
