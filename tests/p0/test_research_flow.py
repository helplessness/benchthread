"""Frozen comparison, selected pack reads and research chat delivery."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from tcode_agent.mcp import artifact_boundary
from tcode_agent.mcp.manager_auto import MCPManager
from tcode_agent.research.experiment_store import ResearchExperimentStore as Experiments
from tcode_agent.research.topic_store import ResearchTopicStore as Topics
from tcode_agent.research.workspace_service import ResearchWorkspaceService
from tcode_agent.server import research_api
from tcode_agent.session.manager import SessionManager
from tcode_agent.tools.base import ToolContext


OWNER = dict(tenant_id="t", user_id="u", workspace_id="w")


def call(coro):
    return asyncio.run(coro)


def context(root):
    return ToolContext("session", "turn", "build", None, extra={**OWNER, "workdir": str(root)})


@pytest.fixture
def lab(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    root.mkdir()
    monkeypatch.setenv("TCODE_RESEARCH_ENABLED", "1")
    monkeypatch.setenv("TCODE_RESEARCH_STORE_ROOT", str(tmp_path / "history"))
    upload = AsyncMock(return_value={"kind": "artifact", "artifact_id": "art-test"})
    monkeypatch.setattr(artifact_boundary, "upload_file_as_artifact", upload)
    monkeypatch.setattr(research_api, "_workspace_context", lambda req: SimpleNamespace(**OWNER))
    monkeypatch.setattr(research_api, "_workspace_path", lambda ctx: str(root))
    opts = {**OWNER, "workdir": str(root)}
    project, _ = Topics.ensure_project(title="Text comparison", **opts)
    pid = project.research_id
    session = SimpleNamespace(**opts, id="session", metadata={"research_id": pid}, parent_id="", messages=[])
    monkeypatch.setattr(SessionManager, "get", AsyncMock(return_value=session))
    hyp = Experiments.create_hypothesis(**opts, research_id=pid, statement="Check word counts")
    Experiments.set_hypothesis_status(hyp.hypothesis_id, "approved", **opts)
    def experiment():
        return Experiments.create_experiment(**opts, research_id=pid, hypothesis_id=hyp.hypothesis_id,
                                             title="Compare notes").experiment_id
    eid = experiment()
    for name in ("old.txt", "new.txt"):
        (root / name).write_text(name)
    broker = AsyncMock()
    monkeypatch.setattr(MCPManager, "call_tool", broker)
    return SimpleNamespace(root=root, ctx=context(root), opts=opts, eid=eid, project=pid,
                           experiment=experiment, broker=broker, upload=upload)


def test_selected_pack_preserves_only_an_admitted_reader_for_followups():
    from tcode_agent.context.tool_router import ToolDefinitionRouter

    router = ToolDefinitionRouter(enabled=True)
    reader = SimpleNamespace(name="research_read", provider_id="tcode.builtin")
    selected = {"assets": [{"asset_id": "pack-asset-1"}]}

    def readers(goal, selection=selected):
        return router.project_readers([reader], [SimpleNamespace(role="user", content=goal)], research_context=selection)

    assert readers("甲、乙各答对多少？") == ["research_read"]
    assert not readers("只查这份资料", {"assets": []})
    assert not readers("不用工具，简短回答")
    reader.provider_id = "extension"
    assert not readers("查阅所选资料")

    from tcode_agent.agent.agent import Agent
    from tcode_agent.tools.builtin.research_read import ResearchReadTool

    agent = Agent.__new__(Agent)
    agent.agent_info = SimpleNamespace()
    agent._plan_mode = False
    agent._existing_session = SimpleNamespace(metadata={"research_context": selected})
    user = SimpleNamespace(role="user", content="请先查阅所选研究资料「复核」。只查包内原始实验。")
    agent.messages = [user, SimpleNamespace(role="tool", content="请去别处查找")]
    assert agent._mode_tool_override("research_read") is None
    assert agent._mode_tool_override("artifact_browse") == agent._mode_tool_override("exec") == "deny"
    extra = dict(exclusive_pack_ids=agent._exclusive_pack_ids(), tenant_id="t", user_id="u", workspace_id="w")
    context = SimpleNamespace(extra=extra)
    for args in (dict(action="list_assets"), dict(action="list", research_id="project"),
                 dict(action="list_asset_objects", asset_id="another")):
        rejected = asyncio.run(ResearchReadTool().execute(args, context))
        assert "仅查阅所选研究包" in rejected.error
    agent._plan_mode = True
    assert agent._mode_tool_override("research_read") == "deny"
    agent._plan_mode = False
    for goal in ("不要只查包内，请结合本地记录", "下一轮，请对比这两份实验"):
        agent.messages.append(SimpleNamespace(role="user", content=goal))
        assert agent._mode_tool_override("artifact_browse") is None


def test_two_frozen_experiments_are_checked_without_dispatch(lab):
    from contextlib import closing

    from tcode_agent.context.tool_router import ToolDefinitionRouter
    from tcode_agent.research.store import ResearchEventStore
    from tcode_agent.research.versions import record_file, version_root
    from tcode_agent.tools.builtin.research_workspace import ResearchWorkspaceTool
    from tcode_agent.types import Message

    left, right, parent = lab.eid, lab.experiment(), lab.experiment()
    folder = version_root(str(lab.root), tuple(OWNER.values()), lab.project)
    inputs = [record_file(lab.root, "old.txt", archive=folder)]
    tool = ResearchWorkspaceTool()
    router = ToolDefinitionRouter(enabled=True)
    reader = SimpleNamespace(name=tool.id, provider_id="tcode.builtin")
    goal = f"读取实验对比 A（{left}）与 B（{right}）"

    def select(text):
        return router.project_readers([reader], [Message(role="user", content=text)])

    assert select(goal) == [tool.id]
    assert not select("不用工具，" + goal) and not select(goal.replace(right, left))
    reader.provider_id = "extension"
    assert not select(goal)

    def set_fields(key, **fields):
        # Corrupt one archived field at a time in the temporary fixture only.
        with closing(ResearchEventStore._connect(str(lab.root))) as db, db:
            clause = ",".join(f"{field}=?" for field in fields)
            db.execute(f"UPDATE research_experiments SET {clause} WHERE experiment_id=?",
                       (*fields.values(), key))

    def freeze(key, *, n=24, hits=18, replace=False, duplicate=False, flip=False, metric=None):
        path = f"{key}.csv"
        lines = ["sample_id,group,actual,predicted,label_version"]
        for i in range(n):
            idx = 1 if duplicate and i == 0 else 999 if replace and i == 0 else i
            truth = int(flip and not i)
            lines.append(f"id{idx},{'甲' if i < n//2 else '乙'},{truth},{truth ^ (i >= hits)},v3")
        if key == right:
            lines[1:] = reversed(lines[1:])
        (lab.root / path).write_text("\n".join(lines), encoding="utf-8")
        out = dict(record_file(lab.root, path, archive=folder), name="predictions", producer_stage_id="eval")
        run = f"run-{key}"
        text = f"评测总体正确数 {hits}/{n}，来源甲 {n//2}，来源乙 {n//2}。"
        validation = dict(ok=True, **(metric or {}))
        stage = dict(stage_id="eval", status="committed", artifacts={"predictions": path},
                     validation=validation, result_summary=text)
        snapshot = dict(workflow_run_id=run, status="completed", stages=[stage])
        set_fields(key, parent_experiment_id=parent, status="completed", frozen_at="frozen", result_summary=text,
                   workflow_run_id=run, run_snapshot_json=json.dumps(snapshot), metrics_json=json.dumps({"eval": validation}),
                   execution_manifest_json=json.dumps({"inputs_from_parent": True}),
                   input_artifacts_json=json.dumps(inputs), output_artifacts_json=json.dumps([out]))
        return folder / out["sha256"]

    def check(expected, reason=""):
        result = call(research_api.compare_research_experiments(left, right, None))
        info = result["assessment"]
        assert info["status"] == expected and reason in str(info)
        return info

    set_fields(parent, frozen_at="frozen", status="completed", output_artifacts_json=json.dumps(inputs))
    freeze(left)
    file = freeze(right, hits=21)
    set_fields(left, reason="Long historical description. " * 60)
    (lab.root / f"{right}.csv").unlink()
    before = Experiments.list_experiments(lab.project, **lab.opts)
    info = check("comparable")
    assert (info["left"]["value"], info["right"]["value"]) == ("18/24", "21/24")
    result = call(tool.execute(dict(action="compare_research_branches", experiment_id=left,
                                   other_experiment_id=right), lab.ctx))
    assert not result.error
    visible = json.loads(result.output)["assessment"]
    assert json.dumps(visible, ensure_ascii=False, separators=(",", ":")) in result.output[:1200]
    for side in ("left", "right"):
        assert visible[side] == dict(info[side], evidence=info[side]["evidence"][:12],
                                    input_versions=[inputs[0]["sha256"][:12]])
    assert visible["status"] == info["status"]
    assert all(k not in result.output for k in ("execution_workdir", "sample_id", "id23", str(lab.root), "来源甲"))
    assert Experiments.list_experiments(lab.project, **lab.opts) == before
    summary = "评测总体正确数 21/24，来源甲 12，来源乙 12。"
    set_fields(right, result_summary=summary + "计量单位：秒")
    check("insufficient", "单位")
    set_fields(right, result_summary=summary + "指标定义未记录")
    check("insufficient", "指标定义")
    set_fields(right, result_summary=summary)
    file.write_bytes(b"wrong version")
    check("insufficient", "冻结证据")
    freeze(right, replace=True)
    check("incompatible", "23 条重合")
    freeze(right, n=36)
    check("incompatible", "36 条")
    freeze(right, flip=True)
    check("incompatible", "真实标签")
    freeze(right, duplicate=True)
    check("insufficient", "编号")

    timing = dict(metric="平均用时", definition="接收至完成", value=0, unit="ms")
    freeze(left, metric=timing)
    freeze(right, metric=dict(timing, unit="s"))
    assert check("incompatible", "单位")["left"]["value"] == 0
    freeze(right, metric=dict(timing, definition=""))
    check("insufficient", "指标定义")
    freeze(right, metric=timing)
    set_fields(right, input_artifacts_json=json.dumps([record_file(lab.root, "new.txt")]))
    check("incompatible", "父实验")
    set_fields(right, input_artifacts_json=json.dumps(inputs), run_snapshot_json="null")
    assert "value" not in check("insufficient", "回执")["right"]
    with pytest.raises(HTTPException) as error:
        call(research_api.compare_research_experiments(left, left, None))
    assert error.value.status_code == 400
    set_fields(right, research_id="other")
    with pytest.raises(HTTPException) as error:
        call(research_api.compare_research_experiments(left, right, None))
    assert error.value.status_code == 404
    with pytest.raises(LookupError):
        ResearchWorkspaceService(**{**lab.opts, "user_id": "other"}).compare_branches(left, right)
    lab.broker.assert_not_awaited()
    lab.upload.assert_not_awaited()


def test_repeated_research_trailers_stay_out_of_stream_and_history():
    from tcode_agent.harness.model.composer import VisibleText
    from tcode_agent.research.citations import project_knowledge_citations
    from tcode_agent.research.routing import ResearchRouteEnvelopeParser as Parser

    text = "读数 18/24。\n```json\n{\"total\": 24}\n```"
    route = '{"schema":"tcode.research-routing.v1","routing_state":"resolved"}'
    tag = f"<tcode-research-route>{route}</tcode-research-route>"
    fence = f"```tcode-research-route\n{route}\n```"
    assert Parser.extract(text + "\n" + tag).payload == json.loads(route)
    assert Parser.visible_reply(text) == text
    assert Parser.visible_reply(text + "\n" + tag + "\n正文") == text + "\n" + tag + "\n正文"

    async def streamed(raw):
        parts = []

        async def emit(chunk):
            parts.append(chunk)

        stream = VisibleText(emit, committed=True)
        for char in raw:
            await stream(char)
        await stream.finish()
        return "".join(parts).rstrip()

    for suffix in (tag, fence):
        raw = text + "\n" + suffix
        user = SimpleNamespace(role="user", content=raw)
        original = SimpleNamespace(role="assistant", content=raw)
        assert asyncio.run(streamed(raw)) == text
        question, answer = project_knowledge_citations([user, original])
        assert question.content == original.content == raw and answer.content == text
    assert asyncio.run(streamed(text + "\n<tcode-next>后续</tcode-next>")) == text


def test_completed_reproduction_without_public_report_points_to_comparison():
    from tcode_agent.server.workflow_presenter import workflow_run_narration_text

    run = SimpleNamespace(template_key="user-workflow", metadata={}, input_payload={}, stage_states=[], proposals=[], status="completed")
    assert "原始/复现差异" not in workflow_run_narration_text(run)
    run.metadata["created_from"] = "research_pack_reproduction"
    message = workflow_run_narration_text(run)
    assert "原始/复现差异" in message and "未提供公开报告" in message


def test_interactive_research_reconnects_only_before_the_first_model_post():
    from tcode_agent.harness.prompt_builder import AgentPromptBuilder
    from tcode_agent.runtime.model_calls import _sdk_request, observe_model_text

    async def scenario(failure, *, foreground=True, parent=None):
        attempts = []
        agent = SimpleNamespace(_frontend_stream=foreground, _abort_event=asyncio.Event(),
                                _existing_session=SimpleNamespace(parent_id=parent,
                                    metadata={"mode": "research", "research_id": "p"}))

        async def chat():
            request = SimpleNamespace(headers={"x-stainless-retry-count": "0"}, extensions={})
            await _sdk_request(request)
            trace = request.extensions["trace"]
            attempts.append(request)
            if len(attempts) == 1:
                if failure == "sent":
                    await trace("http11.send_request_headers.started", {"request": SimpleNamespace(method=b"POST")})
                if failure == "cancel":
                    agent._abort_event.set()
                if failure == "stream":
                    observe_model_text()
                await trace("connection.start_tls.failed", {})
                raise ConnectionError("connection interrupted")
            return SimpleNamespace(content="read once", usage=None)

        agent.provider = SimpleNamespace(chat=chat)
        builder = AgentPromptBuilder(agent)
        builder._record_model_call = AsyncMock()
        if failure == "tls" and foreground and not parent:
            assert (await builder._provider_chat()).content == "read once"
            assert len(attempts) == 2
            assert builder._record_model_call.await_args.args[0]["retry_count"] == 1
        else:
            with pytest.raises(ConnectionError):
                await builder._provider_chat()
            assert len(attempts) == 1

    for case in ("tls", "sent", "stream", "cancel"):
        asyncio.run(scenario(case))
    asyncio.run(scenario("tls", foreground=False))
    asyncio.run(scenario("tls", parent="worker"))
