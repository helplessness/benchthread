"""Turn-scoped Job Protocol bindings. No network, models, or compute process."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from tcode_agent.mcp.agent_integration import MCPTool
from tcode_agent.mcp.manager_auto import MCPManager
from tcode_agent.mcp.site_targets import current_catalog, turn_catalog
from tcode_agent.protocol.compute import file_fields, valid_inputs
from tcode_agent.runtime.async_resume import active_origin
from tcode_agent.server.compute import chat
from tcode_agent.tools.base import ToolContext


def test_local_broker_explains_flat_parameters_only_for_open_proxy_envelope():
    server = "job-protocol-mcp"
    spec = {"type": "object", "properties": {"input": {"type": "object", "additionalProperties": True}},
            "required": ["input"]}
    tool = MCPTool(server, "submit_job", "Submit.", spec)
    assert "target_server" in tool.description and "target_tool" in tool.description
    assert "同层" in tool.description and "arguments" in tool.description
    assert tool.parameters.model_json_schema() == spec
    declared = {**spec, "properties": {"input": {"type": "object", "properties": {"arguments": {"type": "object"}}}}}
    for other in (
        MCPTool("custom", "submit_job", "Submit.", spec),
        MCPTool(server, "submit_job", "Submit.", spec, {"siteTurn": "bound"}),
        MCPTool(server, "submit_job", "Submit.", declared),
    ):
        assert "同层" not in other.description


def item(name, oid):
    return {
        "size": 6,
        "manifest": {"kind": "artifact", "name": name, "files": [
            {"relative_path": name, "sha256": "d" * 64, "size": 6},
        ]},
        "ref": dict(kind="artifact", artifact_id=oid, version="a" * 64,
                    service_id="lab", space_id="e" * 64),
    }


@pytest.fixture
def target():
    def field(title, ext):
        return {"type": "object", "title": title, "x-file-extensions": ext,
                "properties": {"kind": {"const": "artifact"}, "artifact_id": {"type": "string"}}}
    props = {"source": field("原始文件", [".csv"]), "index": field("索引", [".csv", ".idx"])}
    return dict(target_id="pair", tool="compare", label="验证", target_version="v-1", contract_digest="sha256:" + "a" * 64,
                output={"contract": "artifact-bundle-v1"},
                files=[dict(pointer="/" + k, kind="file", transport="artifact") for k in props],
                input_schema=dict(type="object", properties=props, required=list(props)))


def test_accepted_station_reply_cannot_direct_the_user_to_a_prior_execution():
    from tcode_agent.harness.turn.response import _checked_receipt_text

    new, old = "exec-" + "a" * 32, "exec-" + "b" * 32
    stale = f"异步任务已受理，任务 ID 为 {old}，可从看板取消。"
    turn = SimpleNamespace(station_receipts={})
    assert _checked_receipt_text(turn, stale) == stale  # ordinary history, not a new submission
    turn.station_receipts[new] = "本站已收到任务，结果还在等待中。"
    current = f"已提交一次，编号 `{new}`。"
    assert _checked_receipt_text(turn, current) == current
    assert _checked_receipt_text(turn, "已提交。") == "已提交。"
    for wrong in (stale, current + stale, f"[取消](/{old})", old[:13]):
        checked = _checked_receipt_text(turn, wrong)
        assert old[:13] not in checked and new in checked and "取消" not in checked
        assert turn.station_receipts[new] in checked
    turn.station_receipts[old] = "另一份站内受理回执"
    assert _checked_receipt_text(turn, current + stale) == current + stale


def test_match_unique_or_explain_only_missing(target):
    options, reason = chat.file_choices(target, ["A.idx", "B.csv"])
    assert not reason and list(options) == ["source", "index"]
    assert [pair[1] for pair in options.values()] == ["B.csv", "A.idx"]
    _, reason = chat.file_choices(target, ["A.idx"])
    assert "1 个原始文件（.csv）" in reason and "索引" not in reason
    assert "附件按钮" in reason and "从本站文件选择" in reason
    for names in ([], ["A.csv", "B.csv"], ["A.csv", "A.idx", "B.idx"], ["A.csv"], ["A.txt", "B.txt"]):
        chosen, notice = chat.file_choices(target, names)
        assert not chosen and notice
    del target["input_schema"]["properties"]["source"]["x-file-extensions"]
    # An absent hint is generic. Both roles could be the CSV, so ask instead of hiding.
    chosen, notice = chat.file_choices(target, ["A.idx", "B.csv"])
    assert not chosen and notice


def test_optional_file_slots_do_not_hide_a_target_or_grant_extra_inputs(target):
    # A real station can advertise additional optional file fields that do
    # not have a safe, unambiguous automatic attachment mapping.
    for i in range(7):
        key = f"optional_{i}"
        target["input_schema"]["properties"][key] = {
            "type": "object", "properties": {"kind": {"const": "artifact"}, "artifact_id": {"type": "string"}}
        }
        target["files"].append(dict(pointer="/" + key, kind="file", transport="artifact"))
    _, question = chat.file_choices(target, [])
    assert "原始文件" in question and "索引" in question and "optional" not in question
    assigned, question = chat.file_choices(target, ["A.idx", "B.csv"])
    assert not question and set(assigned) == {"index", "source"}
    choice = chat.Choice(target, assigned, question)
    assert set(choice.schema()["properties"]) == {"index", "source"}
    selected = {"A.idx": item("A.idx", "a"), "B.csv": item("B.csv", "b")}
    task = choice.submission(dict(index="A.idx", source="B.csv"), selected, "a" * 64)
    assert chat.file_choices(target, ["A.idx", "B.csv", "C.dat"])[1]
    assert valid_inputs(target["files"], target["input_schema"], task)
    with pytest.raises(chat.Rejected):
        choice.submission(dict(index="A.idx", source="B.csv", optional_1="C.dat"), selected, "a" * 64)


@pytest.mark.parametrize("text", [
    "a.csv 是原始文件，b.csv 是索引。",
    "请把 a.csv 作为原始文件，b.csv 用作索引，继续。",
    "use a.csv as source, b.csv as index",
    "索引是“b.csv”，原始文件是“a.csv”",
])
def test_explicit_roles_only_narrow_authorized_options(target, text):
    for selected in (["a.csv", "b.csv"], ["b.csv", "a.csv"]):
        assert chat.file_choices(target, selected)[1]
        matched, question = chat.file_choices(target, selected, text=text)
        assert not question and matched == {"source": ("原始文件", "a.csv"), "index": ("索引", "b.csv")}


@pytest.mark.parametrize("text", [
    "a.csv 是原始文件", "a.csv 是原始文件，c.csv 是索引",
    "a.csv 不是原始文件，b.csv 是索引", "a.csv 是索引，b.csv 是索引",
    "a.csv 是原始文件，b.csv 是索引，a.csv 是索引",
    "/workspace/a.csv 是原始文件，b.csv 是索引", "a.csv b.csv",
    "a.csv 是原始文件，b.csv 是索引，暂不提交", "a.csv 是原始文件，b.csv 是索引？",
])
def test_partial_or_invalid_clarification_never_grants_a_reference(target, text):
    fields, notice = chat.file_choices(target, ["a.csv", "b.csv"], text=text)
    assert not fields and notice


def test_clarify_only_previous_visible_user_turn_and_recheck_every_ref(target, monkeypatch):
    from tcode_agent.server import site_turns
    from tcode_agent.session.manager import SessionManager
    from tcode_agent.server import direct_mcp
    monkeypatch.setattr(chat, "subject", lambda _: ("site", "tenant", "subject"))
    monkeypatch.setattr(direct_mcp, "definitions", lambda *a: {})
    service = SimpleNamespace(targets=lambda _: {"targets": [target]}, enabled=True)
    monkeypatch.setattr(chat, "current", lambda: SimpleNamespace(compute=service))
    session = SimpleNamespace(id="s")
    origin = dict(session_id="s", request_id="req")
    messages = [SimpleNamespace(id="prior", role="user"), SimpleNamespace(role="assistant", tool_calls=[])]
    monkeypatch.setattr(SessionManager, "visible_messages", lambda _: messages)
    refs = {"a.csv": {"kind": "artifact", "version": "a"}, "b.csv": {"kind": "artifact", "version": "b"}}
    monkeypatch.setattr(site_turns, "attachments", lambda s, i: refs if i == "prior" else {})
    reads = []
    def select(actor, supplied):
        reads.append(supplied)
        return {name: {"ref": value} for name, value in refs.items() if value in supplied}
    monkeypatch.setattr(chat, "selected_files", select)
    text = "a.csv 是原始文件，b.csv 是索引"
    def turn(t):
        return chat.catalog(None, origin, [], session=session, text=t)
    assert turn(text).choices[("pair", "compare")].fields["index"][1] == "b.csv"
    assert reads == [list(refs.values())]
    assert not turn("两份资料继续处理").selected
    assert not turn("a.csv 是原始文件，c.csv 是索引").selected
    messages[-1].tool_calls.append(SimpleNamespace(tool_name="mcp_job-protocol-mcp_submit_job",
                                                 metadata={"accepted_async": True}))
    assert not turn(text).selected
    messages[-1].tool_calls.clear()
    messages.append(SimpleNamespace(id="other", role="user"))
    assert not turn(text).selected


def test_each_method_reports_its_own_attachment_question(target, monkeypatch):
    monkeypatch.setattr(chat, "subject", lambda actor: ("site", "tenant", "subject"))
    other = dict(target, target_id="free", tool="plain", files=[], label="无需附件",
                 input_schema={"type": "object", "properties": {}})
    selected = {f: {"ref": {"kind": "artifact"}} for f in ("a.csv", "b.csv")}
    turn = chat.Turn(None, dict(session_id="s", request_id="r"), selected,
                     SimpleNamespace(targets=lambda _: {"targets": [other, target]}))
    for method in ("describe_target_tool", "submit_job"):
        description = turn.definitions()["mcp_job-protocol-mcp_" + method]["description"]
        assert "pair/compare" in description
        assert "请核对原始文件、索引对应的附件" in description
        assert "a.csv" not in description and "b.csv" not in description


def test_mixed_routes_do_not_offer_another_targets_defaults(target, monkeypatch):
    monkeypatch.setattr(chat, "subject", lambda actor: ("site", "tenant", "subject"))
    def spec(name, fields):
        return dict(target, target_id=name, tool=name, label=name, files=[],
                    input_schema=dict(type="object", properties=fields, additionalProperties=False))
    delay = dict(type="integer", default=2, description="秒")
    common = dict(type="string", default="compact")
    numbers = spec("numbers", {"values": {"type": "array"}, "format": common})
    report = spec("report", {"delay": delay, "format": common})
    def shape(*targets):
        turn = chat.Turn(None, dict(session_id="s", request_id="r"), {},
                         SimpleNamespace(targets=lambda _: {"targets": targets}))
        tool = turn.definitions()["mcp_job-protocol-mcp_submit_job"]
        return tool["inputSchema"]["properties"]["input"]["properties"]
    mixed = shape(numbers, report)
    assert "default" not in mixed["delay"] and "report/report" in mixed["delay"]["description"]
    assert mixed["delay"]["description"].endswith("秒")
    assert mixed["format"] == common and "numbers/numbers" in mixed["values"]["description"]
    assert shape(report)["delay"] == delay == dict(type="integer", default=2, description="秒")


def test_two_services_expose_actual_fields_and_bind_only_the_unique_selection(target, monkeypatch):
    monkeypatch.setattr(chat, "subject", lambda actor: ("site", "tenant", "subject"))
    text = dict(target, target_id="sample", tool="words", label="统计",
                files=[dict(pointer="/file", kind="file", transport="artifact")],
                input_schema=dict(type="object", required=["file"], properties={
                    "file": {"type": "object", "title": "文本", "x-file-extensions": [".txt"]}}))
    selected = {"notes.txt": item("notes.txt", "id-x")}
    service = SimpleNamespace(targets=lambda _: {"targets": [target, text]})
    turn = chat.Turn(None, dict(session_id="session", request_id="request"), selected, service)
    tool = turn.definitions()["mcp_job-protocol-mcp_submit_job"]
    fields = tool["inputSchema"]["properties"]["input"]
    assert not fields["additionalProperties"]
    assert fields["properties"]["file"]["enum"] == ["notes.txt"]
    assert fields["required"] == ["target_server", "target_tool"]
    chosen = turn.choices[("sample", "words")]
    task = chosen.submission({}, selected, turn.stamp)
    assert task.inputs[0].ref == selected["notes.txt"]["ref"]
    assert task == chosen.submission({"file": "notes.txt"}, selected, turn.stamp)
    for invalid in [{"attachment": "notes.txt"}, {"file": "other.txt"}, {"file": "/tmp/notes.txt"}]:
        with pytest.raises(chat.Rejected):
            chosen.submission(invalid, selected, turn.stamp)
    with pytest.raises(chat.Rejected):
        turn.choices[("pair", "compare")].submission({}, selected, turn.stamp)


@pytest.mark.parametrize("members, fits", [
    (["a.csv", "B.CSV"], True),
    (["report.txt", "report.xml"], False),
    (["a.csv", "other.txt"], False),
    ([], False),
])
def test_directory_format_checks_each_member_instead_of_the_display_name(target, members, fits):
    target["files"] = [dict(pointer="/source", kind="file_or_directory", transport="artifact")]
    target["input_schema"]["required"] = ["source"]
    bundle = item("reports.csv", "b")
    bundle["ref"].update(kind="artifact_bundle", bundle_id=bundle["ref"].pop("artifact_id"))
    bundle["manifest"].update(kind="artifact_bundle", files=[dict(relative_path=p) for p in members])
    choice, question = chat.file_choices(target, {"reports.csv": bundle})
    if fits:
        assert not question and choice["source"][1] == "reports.csv"
    else:
        assert not choice and ".csv" in question


def test_public_example_file_or_folder_and_no_hint():
    from pathlib import Path
    import json
    examples = Path(__file__).resolve().parents[2] / "examples" / "third_party_mcp"
    decl = json.loads((examples / "async-plugin/async-targets.json").read_text())
    tool = decl["targets"][0]["tools"][0]
    spec = dict(target_id="compute", tool="predict", label="Example", target_version="v-1",
                contract_digest="sha256:" + "a" * 64, output=tool["output"],
                files=tool["files"], input_schema=tool["inputSchema"])
    file = item("source.dat", "a")
    bundle = item("folder", "b")
    bundle["ref"].update(kind="artifact_bundle", bundle_id=bundle["ref"].pop("artifact_id"))
    bundle["manifest"]["kind"] = "artifact_bundle"
    for name, value, key in [("source.dat", file, "input_file"), ("folder", bundle, "input_directory")]:
        selected = {name: value}
        assignment, question = chat.file_choices(spec, selected)
        assert not question and list(assignment) == [key]
        choice = chat.Choice(spec, assignment, question)
        task = choice.submission({"delay_seconds": 2}, selected, "a" * 64)
        assert valid_inputs(spec["files"], spec["input_schema"], task)
        assert task.inputs[0].ref == value["ref"]
        assert task.parameters[key]["kind"] == value["ref"]["kind"]
    missing = chat.file_choices(spec, [])[1]
    assert "1 个文件 或 1 个文件夹" in missing
    assert "用于计算" in missing and "input_" not in missing
    assert "从本站文件选择" in missing


def test_exclusive_file_or_list_preserves_order_and_pins_every_input(target):
    schema = target["input_schema"]
    props = schema["properties"]
    props["index"] = dict(type="array", items=props["source"], maxItems=64)
    schema.update(required=[], oneOf=[{"required": [k]} for k in props])
    for n in (1, 2, 12, 64):
        selected = {f"{i}.csv": item(f"{i}.csv", f"id-{i}") for i in reversed(range(n))}
        choice = chat.Choice(target, *chat.file_choices(target, selected))
        assert not choice.question and list(choice.fields) == (["source"] if n == 1 else ["index"])
        task = choice.submission({}, selected, "b" * 64)
        assert valid_inputs(target["files"], schema, task)
        assert [f.ref for f in task.inputs] == [s["ref"] for s in selected.values()]
        if n > 1:
            assert task.inputs[-1].pointer == f"/index/{n - 1}"
            with pytest.raises(chat.Rejected):
                choice.submission({"index": list(reversed(selected))}, selected, "b" * 64)
    assert chat.file_choices(target, [f"{i}.csv" for i in range(65)])[1]
    assert chat.file_choices(target, ["wrong.bin"])[1]


def test_declared_list_limit_shared_by_preflight_picker_and_admission(target):
    target["files"] = target["files"][:1]
    schema = target["input_schema"]
    prop = dict(type="array", items=schema["properties"]["source"], minItems=2, maxItems=3)
    schema.update(required=["source"], properties={"source": prop})
    file_fields(target["files"], schema)
    for count in (0, 1, 2, 3, 4, 64, 65):
        selected = {f"{i}.csv": item(f"{i}.csv", f"id-{i}") for i in range(count)}
        choice = chat.Choice(target, *chat.file_choices(target, selected))
        if count not in (2, 3):
            assert choice.question
            continue
        assert not choice.question
        task = choice.submission({}, selected, "b" * 64)
        assert valid_inputs(target["files"], schema, task)
        prop["maxItems"] = 1
        assert not valid_inputs(target["files"], schema, task)
        prop["maxItems"] = 3
    for extra in ({"minItems": 65}, {"maxItems": 0}, {"prefixItems": [prop["items"]]}):
        schema["properties"]["source"] = dict(prop, **extra)
        with pytest.raises(ValueError, match="unsupported file list"):
            file_fields(target["files"], schema)


def test_optional_role_must_match_and_context_is_not_a_tool_argument(target):
    schema = target["input_schema"]
    schema["required"] = ["source"]
    target.update(context_revision="ctx-v1", call_context_schema={
        "type": "object", "properties": {"project": {"type": "string"}},
        "required": ["project"], "additionalProperties": False})
    for names in (["source.csv"], ["source.csv", "pair.idx"]):
        selected = {n: item(n, str(i)) for i, n in enumerate(names)}
        choice = chat.Choice(target, *chat.file_choices(target, selected))
        assert not choice.question
        with pytest.raises(chat.Rejected):
            choice.submission({}, selected, "a" * 64)
        task = choice.submission({"_tcode_context": {"project": "user-chosen"}}, selected, "a" * 64)
        assert len(task.inputs) == len(names) and "_tcode_context" not in task.parameters
        assert task.call_context.values == {"project": "user-chosen"}


def test_exact_version_and_scope_only(monkeypatch):
    info = item("A.idx", "a")
    monkeypatch.setattr(chat, "subject", lambda actor: "scope")
    monkeypatch.setattr(chat, "file_access", lambda scope, *, actor: object())
    monkeypatch.setattr(chat, "invoke", lambda access, op, ref: info)
    ref = info["ref"]
    assert chat.selected_files("actor", [ref]) == {"A.idx": info}
    for invalid in ([{**ref, "path": "x"}], [{**ref, "space_id": "b" * 64}],
                    [{**ref, "version": "c" * 64}], [ref, ref], ["path"], [ref] * 9):
        with pytest.raises(chat.Rejected):
            chat.selected_files("actor", invalid)


@pytest.mark.parametrize("case", ["preflight", "busy", "different_request", "no_proof", "late_timeout"])
def test_only_verified_preflight_rejection_can_report_not_sent(target, monkeypatch, case):
    monkeypatch.setattr(chat, "subject", lambda actor: ("site", "tenant", "subject"))
    actor = SimpleNamespace(check=lambda: True)
    origin = dict(session_id="s", request_id="r")

    async def fail(_actor, request, *, session):
        if case == "late_timeout":
            raise TimeoutError()
        error = chat.Rejected(503, "session_busy" if case == "busy" else "target_unavailable")
        if case != "no_proof":
            error.request_id = request.request_id if case in {"preflight", "busy"} else "other"
        raise error

    service = SimpleNamespace(targets=lambda _: {"targets": [target]}, submit=AsyncMock(side_effect=fail))
    turn = chat.Turn(actor, origin, {"A.idx": item("A.idx", "id-i"), "B.csv": item("B.csv", "id-s")}, service)
    desc = turn.definitions()["mcp_job-protocol-mcp_submit_job"]
    tool = MCPTool(desc["server"], desc["tool"], desc["description"], desc["inputSchema"], desc["_meta"])
    args = dict(target_server="pair", target_tool="compare", target_args=dict(index="A.idx", source="B.csv"))
    stamp, token = active_origin.set(origin), turn_catalog.set(turn)
    try:
        answer = asyncio.run(turn.call(tool, args, ToolContext("s", "m", "build", None)))
    finally:
        turn_catalog.reset(token)
        active_origin.reset(stamp)
    service.submit.assert_awaited_once()
    assert answer.metadata["should_end_turn"] and not answer.metadata.get("accepted_async")
    if case in {"preflight", "busy"}:
        assert answer.metadata["submission_state"] == "submission_not_sent" and "未提交" in answer.output
    else:
        assert "submission_state" not in answer.metadata and "请勿重复提交" in answer.output


def test_site_catalog_only_while_current_and_no_cross_session_or_implicit_grants(target, monkeypatch):
    target["description"] = "Compare the provided index and source."
    monkeypatch.setattr(chat, "subject", lambda actor: ("site", "tenant", "subject"))
    monkeypatch.setattr(MCPManager, "_initialized", True)
    monkeypatch.setattr(MCPManager, "_clients", {})
    submitted = AsyncMock(return_value=({"execution_id": "exec-current"}, 201))
    service = SimpleNamespace(targets=lambda _: {"targets": [target]}, submit=submitted)
    actor = SimpleNamespace(check=lambda: True)
    origin = dict(session_id="s", request_id="r")
    selected = {"A.idx": item("A.idx", "id-i"), "B.csv": item("B.csv", "id-s")}
    turn = chat.Turn(actor, origin, selected, service)
    ctx = ToolContext("s", "m", "build", None)

    async def run():
        assert not await MCPManager.get_tools()
        stamp = active_origin.set(origin)
        token = turn_catalog.set(turn)
        try:
            tools = await MCPManager.get_tools()
            assert set(tools) == {"mcp_job-protocol-mcp_" + method for method in (
                "submit_job", "describe_target_tool", "get_job_status", "collect_job_result")}
            from tcode_agent.runtime.tool_arguments import validate_tool_arguments
            info = tools["mcp_job-protocol-mcp_describe_target_tool"]
            read = MCPTool(info["server"], info["tool"], info["description"], info["inputSchema"], info["_meta"])
            route = {"target_server": "pair", "target_tool": "compare"}
            for args in (route, {"input": route}, {"input_config": route}):
                assert validate_tool_arguments(read, args).accepted
                answer = await read.execute(args, ctx)
                assert not answer.error and "compare" in answer.output
                assert target["description"] in answer.output
            for args in (dict(route, path="/local"), dict(route, target_server="other"),
                         dict(input=route, other=True), dict(input_config=route, input=route)):
                assert not validate_tool_arguments(read, args).accepted
                assert (await read.execute(args, ctx)).error
            assert not submitted.await_count
            key = "mcp_job-protocol-mcp_submit_job"
            desc = tools[key]
            assert "artifact_id" not in str(desc) and "space_id" not in str(desc)
            adapter = MCPTool(desc["server"], desc["tool"], desc["description"], desc["inputSchema"], desc["_meta"])
            assert adapter.id == key and adapter.is_model_visible
            other = active_origin.set(dict(origin))
            assert current_catalog() is None and not await MCPManager.get_tools()
            active_origin.reset(other)
            fields = dict(index="A.idx", source="B.csv")
            args = dict(target_server="pair", target_tool="compare", **fields)
            old = MCPTool(desc["server"], desc["tool"], desc["description"], desc["inputSchema"])
            assert (await old.execute({"input": args}, ctx)).error
            await adapter.execute({"input": dict(args, index="/local/fake")}, ctx)
            await adapter.execute({"input": dict(args, target_server="other")}, ctx)
            await adapter.execute({"input": args}, ToolContext("s2", "m", "build", None))
            from tcode_agent.mcp import _proxy
            from tcode_agent.agent.agents import BuiltinAgents
            with monkeypatch.context() as patch:
                patch.setattr(BuiltinAgents, "_agent_mcp_config_path", staticmethod(lambda *_: "policy"))
                patch.setattr(BuiltinAgents, "get_agent_mcp_config", staticmethod(
                    lambda *_: {"allowed_tools": "all", "allowed_routed_servers": ["other"]}))
                assert "未获准" in (await adapter.execute({"input": args}, ctx)).error
            assert not submitted.await_count
            shared_proxy = AsyncMock(wraps=_proxy.proxy_submit_job)
            monkeypatch.setattr(_proxy, "proxy_submit_job", shared_proxy)
            result = await adapter.execute({"input": args}, ctx)
            assert result.metadata.get("execution_id") == "exec-current", result.error
            assert "identifier" not in result.metadata  # the tool is not a second alias for the job
            assert shared_proxy.await_count == 1 and shared_proxy.call_args.kwargs["site_tool"] is adapter
            [(passed_actor, task), kwargs] = submitted.call_args
            assert passed_actor is actor and kwargs == {"session": "s"}
            assert valid_inputs(target["files"], target["input_schema"], task)
            assert task.request_id == chat.Turn(actor, dict(origin), selected, service).choices[("pair", "compare")].submission(
                fields, selected, turn.stamp).request_id
            assert chat.Turn(actor, dict(origin, request_id="other"), selected, service).stamp != turn.stamp

            def expired():
                raise HTTPException(401)

            actor.check = expired
            await adapter.execute({"input": args}, ctx)
            assert submitted.await_count == 1
            turn.active = False
            assert (await adapter.execute({"input": args}, ctx)).error
            assert not await MCPManager.get_tools()
        finally:
            turn_catalog.reset(token)
            active_origin.reset(stamp)
        assert current_catalog() is None

    asyncio.run(run())


def test_ordered_proposal_has_stable_slots_for_distinct_site_jobs(monkeypatch):
    from tcode_agent.mcp.site_targets import submit_proposal

    monkeypatch.setattr(chat, "subject", lambda _: ("site", "lab", "member"))
    actor = SimpleNamespace(check=lambda: True)
    origin = dict(session_id="s", request_id="r")
    target = dict(target_id="sample", tool="numbers", label="整数", target_version="v1",
                  contract_digest="sha256:" + "c" * 64, files=[], output={"contract": "json"},
                  input_schema={"type": "object", "properties": {"a": {"type": "integer"}}, "required": ["a"]})
    seen = {}

    async def accept(_actor, req, *, session):
        assert session == "s"
        if req.request_id in seen:
            if seen[req.request_id] != req:
                raise chat.Rejected(409, "idempotency_conflict")
            code = 200
        else:
            seen[req.request_id], code = req, 201
        return {"execution_id": "exec-" + req.request_id[-32:]}, code

    def lookup(_actor, key, *, request):
        assert request
        if key not in seen:
            raise chat.Rejected(404, "not_found")
        return seen[key]

    service = SimpleNamespace(targets=lambda _: {"targets": [target]}, submit=accept, job=lookup)

    def run(values):
        turn = chat.Turn(actor, origin, {}, service)
        desc = turn.definitions()["mcp_job-protocol-mcp_submit_job"]
        tool = MCPTool(desc["server"], desc["tool"], desc["description"], desc["inputSchema"], desc["_meta"])
        stamp, token = active_origin.set(origin), turn_catalog.set(turn)
        statuses = []
        try:
            for group in values:
                proposal = submit_proposal.set(object())
                try:
                    for value in group:
                        args = dict(target_server="sample", target_tool="numbers", target_args={"a": value})
                        res = asyncio.run(turn.call(tool, args, ToolContext("s", "m", "build", None)))
                        statuses.append(res.metadata.get("execution_id"))
                finally:
                    submit_proposal.reset(proposal)
        finally:
            turn_catalog.reset(token)
            active_origin.reset(stamp)
        assert submit_proposal.get() is None
        return statuses

    first, second, repeated, next_step = run([[1, 2, 1], [3]])
    assert first and second and first != second and repeated == first and next_step is None
    assert len(seen) == 2
    stamp = chat.turn_stamp(actor, "s", "r")
    assert list(seen)[0] == "chat-" + stamp and {t.origin_ref for t in seen.values()} == {"src-" + stamp}
    assert run([[1, 2]]) == [first, second]
    assert run([[1, 2, 3]]) == [first, second, None]
    assert run([[1, 3]]) == [first, None]
    assert run([[2, 1]])[0] is None
    assert len(seen) == 2


def test_json_options_and_optional_artifact_remain_independent(target):
    from tcode_agent.server.compute.gateway import payload
    schema = target["input_schema"]
    schema["required"] = ["caption", "settings"]
    schema["properties"].update(
        caption={"type": "string"},
        settings={"type": "object", "required": ["order"], "additionalProperties": False,
                  "properties": {"order": {"type": "array", "items": {"type": "integer"}}}},
    )
    values = {"caption": "file.csv", "settings": {"order": [3, 1, 2]}}
    for selected in ({}, {"subset.idx": item("subset.idx", "q")}):
        choice = chat.Choice(target, *chat.file_choices(target, selected))
        assert not choice.question
        request = choice.submission(values, selected, "c" * 64)
        assert valid_inputs(target["files"], schema, request)
        assert len(request.inputs) == len(selected)
        row = dict(tenant_id="lab", user_id="user", workspace_id="session", run_id="test",
                   target_id="pair", target_version="v-1")
        actual = payload(row, dict(request=request.model_dump(), target=target, mapping={"rules": {}}))["arguments"]
        assert actual == {**values, **({"index": selected["subset.idx"]["ref"]} if selected else {})}
        for invalid in ({"caption": "test"}, {**values, "settings": {"order": ["3"]}},
                        {**values, "source": "file.csv"}):
            with pytest.raises(chat.Rejected):
                choice.submission(invalid, selected, "c" * 64)
    assert chat.file_choices(target, ["ambiguous.csv"])[1]
    assert chat.file_choices(target, ["a.idx", "ignored.png"])[1]


def test_named_optional_slot_without_extension_is_visible_only_when_unambiguous(target):
    schema = target["input_schema"]
    schema["required"] = ["source"]
    extra = schema["properties"]["index"]
    del extra["x-file-extensions"]
    selected = {n: item(n, k) for n, k in [("rows.csv", "x"), ("extra.note", "y")]}
    fields, question = chat.file_choices(target, selected)
    assert not question and fields["index"] == ("索引", "extra.note")
    request = chat.Choice(target, fields, question).submission({}, selected, "a" * 64)
    assert [f.pointer for f in request.inputs] == ["/source", "/index"]
    assert list(chat.file_choices(target, ["rows.csv"])[0]) == ["source"]
    fields, question = chat.file_choices(target, ["rows.csv", "other.csv"])
    assert not fields and "索引" in question and "原始文件" in question
    del extra["title"]
    assert chat.file_choices(target, selected)[1]


@pytest.mark.parametrize("selected_file", [True, False])
def test_user_selection_controls_mixed_exclusive_branch(target, selected_file):
    schema = target["input_schema"]
    schema["required"] = []
    schema["properties"]["note"] = {"type": "string", "minLength": 1}
    schema["oneOf"] = [{"required": ["source"]}, {"required": ["note"]}]
    schema["properties"]["index"]["x-file-extensions"] = [".idx"]
    selected = {"rows.csv": item("rows.csv", "x")} if selected_file else {}
    choice = chat.Choice(target, *chat.file_choices(target, selected))
    assert not choice.question
    assert ("note" in choice.schema()["required"]) != selected_file
    assert ("note" in choice.schema()["properties"]) != selected_file
    args = {} if selected_file else {"note": "plain text"}
    task = choice.submission(args, selected, "b" * 64)
    assert len(task.inputs) == int(selected_file) and valid_inputs(target["files"], schema, task)
    with pytest.raises(chat.Rejected):
        choice.submission({"note": "extra"} if selected_file else {}, selected, "b" * 64)
    if selected_file:
        task.parameters["note"] = "forged"
    else:
        task.parameters.clear()
    assert not valid_inputs(target["files"], schema, task)


@pytest.mark.parametrize("selected_file", [True, False])
def test_inclusive_file_or_value_never_becomes_exclusive(target, selected_file):
    schema = target["input_schema"]
    schema["required"] = []
    schema["properties"]["note"] = {"type": "string", "minLength": 1}
    schema["properties"]["index"]["x-file-extensions"] = [".idx"]
    schema["anyOf"] = [{"required": ["note"]}, {"required": ["source"]}]
    selected = {"rows.csv": item("rows.csv", "x")} if selected_file else {}
    choice = chat.Choice(target, *chat.file_choices(target, selected))
    assert not choice.question and "note" in choice.schema()["properties"]
    assert ("note" in choice.schema()["required"]) != selected_file
    task = choice.submission({"note": "keep"}, selected, "d" * 64)
    assert valid_inputs(target["files"], schema, task)
    assert task.parameters["note"] == "keep" and len(task.inputs) == int(selected_file)
    task.parameters.pop("note")
    assert valid_inputs(target["files"], schema, task) == selected_file
    if selected_file:
        assert "note" not in choice.submission({}, selected, "e" * 64).parameters
    else:
        with pytest.raises(chat.FieldError) as exc:
            choice.submission({}, selected, "e" * 64)
        assert exc.value.field == "note"
    for invalid in ("", None, 0):
        with pytest.raises(chat.FieldError):
            choice.submission({"note": invalid}, selected, "f" * 64)


def test_multiple_overlapping_mixed_choices_are_not_silently_overwritten(target):
    schema = target["input_schema"]
    schema["required"] = []
    schema["properties"].update(note={"type": "string"}, label={"type": "string"})
    schema["oneOf"] = [{"required": ["source"]}, {"required": ["label"]}]
    schema["anyOf"] = [{"required": ["source"]}, {"required": ["note"]}]
    with pytest.raises(ValueError):
        file_fields(target["files"], schema)


def test_all_or_none_for_unsupported_and_ambiguous_attachments(target):
    schema = target["input_schema"]
    schema["properties"]["note"] = {"type": "string"}
    schema["oneOf"] = [{"required": ["source"]}, {"required": ["note"]}]
    assert chat.file_choices(target, ["A.idx", "B.csv"]) is None
    del schema["oneOf"]
    target["files"][0]["pointer"] = "/settings/source"
    assert chat.file_choices(target, ["A.idx", "B.csv"]) is None


@pytest.mark.parametrize("envelope", ["flat", "input", "input_config", "payload"])
def test_station_proxy_preserves_json_business_keys_and_conditions(target, monkeypatch, envelope):
    import json
    from tcode_agent.runtime.tool_arguments import validate_tool_arguments
    from tcode_agent.server.compute.gateway import payload

    monkeypatch.setattr(chat, "subject", lambda _: ("site", "tenant", "member"))
    actual = dict(input={"items": [1, None, "x"]}, payload='{"input": 2}', input_config=[],
                  arguments={"visible": False}, retry_policy=None, count=0, flag=False, mode="bounded")
    props = dict(input={"type": "object"}, payload={"type": "string"}, input_config={"type": "array"},
                 arguments={"type": "object"}, retry_policy={"type": ["string", "null"]},
                 count={"type": "integer", "minimum": 0}, flag={"type": "boolean"}, mode={"enum": ["bounded", "free"]},
                 precision={"type": "integer", "default": 2})
    schema = {"type": "object", "properties": props, "required": ["mode"],
              "if": {"properties": {"mode": {"const": "bounded"}}}, "then": {"required": ["count"]}}
    target.update(files=[], input_schema=schema)
    actor, origin = SimpleNamespace(check=lambda: None), dict(session_id="s", request_id="turn")
    submit = AsyncMock(return_value=({"execution_id": "exec-one"}, 201))
    service = SimpleNamespace(targets=lambda _: {"targets": [target]}, submit=submit)
    turn = chat.Turn(actor, origin, {}, service)
    choice = turn.choices["pair", "compare"]
    assert choice.schema()["then"] == schema["then"]
    desc = turn.definitions()["mcp_job-protocol-mcp_submit_job"]
    tool = MCPTool(desc["server"], desc["tool"], desc["description"], desc["inputSchema"], desc["_meta"])
    ctx = ToolContext("s", "m", "build", None)

    def wrapped(values):
        raw = dict(target_server="pair", target_tool="compare", **values)
        return raw if envelope == "flat" else {envelope: raw}

    async def run():
        stamp, token = active_origin.set(origin), turn_catalog.set(turn)
        try:
            for bad, field in [({"mode": "bounded"}, "count"), (dict(actual, count=-1), "count"),
                               (dict(actual, flag="false"), "flag"), (dict(actual, extra=1), "extra"),
                               (dict(actual, env={}), "env"), (dict(actual, workdir="here"), "workdir")]:
                result = await tool.execute(wrapped(bad), ctx)
                assert field in result.output and "尚未提交" in result.output, (result.error, result.output)
            assert not submit.await_count
            call = wrapped(actual)
            assert validate_tool_arguments(tool, call).accepted
            result = await tool.execute(call, ctx)
            assert result.metadata.get("execution_id") == "exec-one", (result.error, result.output)
            request = submit.await_args.args[1]
            row = dict(tenant_id="tenant", user_id="member", workspace_id="ws", run_id="run",
                       target_id="pair", target_version="v-1")
            args = payload(row, {"request": request.model_dump(), "target": target, "mapping": {"rules": {}}})
            assert json.dumps(args["arguments"], sort_keys=True) == json.dumps(actual, sort_keys=True)
            assert "precision" not in args["arguments"] and not request.inputs
        finally:
            turn_catalog.reset(token)
            active_origin.reset(stamp)

    asyncio.run(run())


@pytest.mark.parametrize("name", ["target_server", "__workspace_root", "tenant_id", "token",
                                  "Authorization", "_tcode_context", "run_id", "command", "env"])
def test_owned_fields_are_not_business_parameters(name):
    from tcode_agent.server.compute.catalog import business_fields
    with pytest.raises(chat.Rejected, match="reserved_parameter"):
        business_fields({"properties": {name: {}}})
