"""Use a real station store and the shared session/continuation path. No model or OS secrets."""
import json
from functools import partial

import pytest

from test_compute_dispatch import rig, submit_session_job, records_digest, set_target
from test_surface import start
from test_site_workflows import signed
from tcode_agent.runtime import async_resume
from tcode_agent.server import site_identity, site_history
from tcode_agent.server.compute import completions
from tcode_agent.session.manager import SessionManager
from tcode_agent.types import Message, ToolCall, ToolState


def test_batch_member_links_never_choose_by_basename_when_ambiguous():
    from tcode_agent.server.compute.catalog import Rejected
    files = [dict(relative_path=path) for path in ("a/out.txt", "b/out.txt", "b/summary.json")]
    assert completions._member_index(files, "b/out.txt") == 1
    assert completions._member_index(files, "summary.json") == 2
    assert completions._member_index(files, "different/out.txt") is None
    with pytest.raises(Rejected, match="ambiguous_member"):
        completions._member_index(files, "out.txt")


def test_fresh_station_read_precedes_resume_request_and_keeps_history_in_order():
    from types import SimpleNamespace
    from tcode_agent.harness.prompt_builder import AgentPromptBuilder

    messages = [SimpleNamespace(role=role) for role in ("user", "assistant", "tool", "assistant", "user")]
    messages.extend([SimpleNamespace(role="user", metadata={"internal": True}),
                     SimpleNamespace(role="user", _internal=True),
                     SimpleNamespace(role="assistant"), SimpleNamespace(role="tool")])
    position = AgentPromptBuilder._resume_position
    assert position(messages, station=True) == 4
    assert position(messages, station=False) == 0
    assert position([], station=True) == 0
    assert position(messages[5:], station=True) == 0


def test_continuation_capsule_only_includes_verified_text_and_keeps_relative_names(monkeypatch):
    from hashlib import sha256
    from tcode_agent.server.compute.catalog import Rejected

    data = [("a/out.log", b"one\n"), ("b/out.log", b"two\t3"), ("raw.bin", b"not text"),
            ("over.txt", b"x" * (24 * 1024)), ("invalid.json", b"\xff"), ("control.md", b"a\x00")]
    members = [dict(relative_path=path, size=len(body), sha256=sha256(body).hexdigest()) for path, body in data]
    receipt = {"ref": "private-ref", "manifest": {"files": members}}
    calls = []
    spec = {"request": {"output_contract": "artifact-bundle-v1"}, "grant": "signed"}
    monkeypatch.setattr(completions, "ownership", lambda row: row["owner"])

    def access(owner, *, actor, expected):
        assert (owner, actor, expected) == ("owner", "actor", "signed")
        return "access"

    def read(client, op, *, ref, index, offset):
        assert (client, op, ref, offset) == ("access", "read", "private-ref", 0)
        calls.append(index)
        return data[index][1]

    monkeypatch.setattr(completions, "file_access", access)
    monkeypatch.setattr(completions, "invoke", read)
    analyze = partial(completions._read_for_analysis, "actor", {"owner": "owner"}, spec, receipt)
    scope = {"task_context": {}, "result": {"workspace_files": ["not-local"]}, "station_output": analyze()}
    assert calls == [0, 1, 4, 5]
    payload = async_resume.resume_context_json(scope)
    assert "private-ref" not in payload
    capsule = json.loads(payload)
    assert "读入 2 个文件" in capsule["file_access"]
    assert "当前工作区" not in capsule["file_access"]
    assert [(m["name"], m.get("text")) for m in capsule["station_output"]["members"]] == [
        ("a/out.log", "one\n"), ("b/out.log", "two\t3"), ("raw.bin", None),
        ("over.txt", None), ("invalid.json", None), ("control.md", None)]
    members[0]["sha256"] = "0" * 64
    with pytest.raises(Rejected):
        analyze()
    del scope["station_output"]
    assert "当前工作区" in json.loads(async_resume.resume_context_json(scope))["file_access"]


def test_file_output_reservation_counts_verified_members_and_keeps_operator_limits():
    from types import SimpleNamespace
    from tcode_agent.server.compute.station import output_budget

    req = SimpleNamespace(output_contract="artifact-bundle-v1", inputs=[SimpleNamespace(size=64)])
    assert output_budget(req, 0) == (256 * 1024 + 64, 2)
    assert output_budget(req, 1) == (256 * 1024 + 64, 3)
    assert output_budget(req, 2) == (512 * 1024 + 64, 5)
    assert output_budget(req, 64) == (64 * 256 * 1024 + 64, 129)
    assert output_budget(req, 2, dict(bytes=900, members=1)) == (900, 2)
    from tcode_artifacts.space import MAX_BYTES, MAX_MEMBERS

    req.inputs[0].size = MAX_BYTES
    assert output_budget(req, MAX_MEMBERS) == (MAX_BYTES, MAX_MEMBERS + 1)
    req.output_contract = "json"
    assert output_budget(req, 2) == (0, 0)


@pytest.mark.parametrize("result", [{"sum": 1138}, {}])
def test_file_input_with_inline_result_has_no_missing_delivery(result):
    from tcode_agent.server.compute.sessions import _issue

    row = dict(execution_id="sample", target_label="Sum", target_server="one", target_tool="sum",
               attempt=1, revision=5, accepted_at="now", updated_ms=1000, started_ms=900,
               stop_origin=None, execution_state="succeeded", publication_state="none",
               check_state="known", allowed_actions=[], file_required=True, result=result)
    issue = _issue(row, None)
    assert issue["state"] == "completed"
    assert json.loads(issue["result_summary"]) == result
    assert issue["workspace"]["result_revision"] == row["revision"]
    assert "artifact_catalog" not in issue["workspace"]
    missing = _issue(dict(row, result=None, publication_state="published"), None)
    assert "暂时无法读取结果文件" in missing["result_summary"]
    assert "result_revision" not in missing["workspace"]


@pytest.mark.parametrize("check, status, transfer", [
    ("known", "running", "publishing"), ("unknown", "pending", "publication_held"),
])
def test_computed_but_unpublished_job_is_not_a_download_or_completion(check, status, transfer):
    from tcode_agent.server.compute.sessions import _issue

    row = dict(execution_id="sample", target_label="Reports", target_server="one", target_tool="report",
               attempt=1, revision=5, accepted_at="now", updated_ms=1000, started_ms=900,
               stop_origin=None, execution_state="succeeded", publication_state="pending",
               check_state=check, allowed_actions=[], file_required=True)
    issue = _issue(row, None)
    assert issue["state"] == status and issue["workspace"]["transfer_state"] == transfer
    assert "计算已完成" in issue["result_summary"]
    assert not {"handoff", "artifact_catalog", "result_revision", "completed_at"} & issue["workspace"].keys()
    assert not any(issue["workspace"]["action_policy"].values())


def bind(s, owner, rig):
    _, sid = start(s, owner)
    key = submit_session_job(owner, "chat-" + "a" * 64, sid)
    portal = s.client().portal

    def append(session):
        task = ToolCall("mcp_job-protocol-mcp_submit_job", "submitted", {}, state=ToolState.COMPLETED,
                        metadata={"accepted_async": True, "execution_id": key})
        session.messages.extend([
            Message("user", "统计这两个数并解释结果", id="original"),
            Message("assistant", "已受理", id="answer", parent_id="original", tool_calls=[task]),
            Message("user", "下一条不相关的问题", id="later"),
        ])
        session.metadata["last_turn"] = {"user_message_id": "original", "assistant_message_id": "answer"}
        return True

    with signed(owner):
        assert portal.call(SessionManager.mutate, sid, append)
    rig.run()
    rig.tick(4)
    assert rig.rows()[0]["queue_state"] == "done"
    return key, sid


def principal(who):
    return site_identity.identify(who.client.cookies[site_identity.COOKIE])


def test_same_number_two_sites_replay_and_continue_independently(rig, monkeypatch):
    # Each server owns its own SQLite files. Only the execution ID is fixed.
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from uuid import UUID, uuid4
    from tcode_agent.server.compute import station

    rig.remote = "completed"
    key = "exec-" + "7" * 32
    sessions = {}
    for name in ("north", "south"):
        with rig.server(name) as s:
            owner = s.owner()
            with monkeypatch.context() as patch:
                ids = iter((UUID(hex=key[5:]), uuid4()))
                patch.setattr(station, "uuid4", lambda: next(ids))
                execution, sid = bind(s, owner, rig)
            assert execution == key and sid not in sessions.values()
            sessions[name] = sid
            # North loses the delivery before shutdown. South delivers first.
            if name == "south":
                s.client().portal.call(completions.deliver, rig.svc, key)
    assert rig.count("submitTool") == 2

    for name, advance in [("north", True), ("north", False), ("south", True), ("south", False)]:
        with rig.server(name) as s:
            sid = sessions[name]
            owner, portal = s.owner(), s.client().portal
            before = [records_digest(p) for p in (rig.station, rig.gateway)]
            for _ in range(2):
                portal.call(completions.deliver, rig.svc, key)
            [card] = owner.get("async-completions")["events"]
            assert card["identifier"] == key and card["session_id"] == sid
            assert bool(owner.get("async-completions?unread_only=true")["events"]) == advance
            with signed(owner):
                session = portal.call(SessionManager.get, sid)
            assert sum(m.presentation == "async_completion" for m in session.messages) == 1
            if advance:
                assert card["can_continue"]
                auth = principal(owner)
                ready = Barrier(2)

                def claim(request):
                    with signed(owner):
                        ready.wait(timeout=10)
                        try:
                            return async_resume.claim_resume(session, key, request, station_actor=auth)
                        except ValueError as exc:
                            assert "already_claimed" in str(exc)
                            return None

                with ThreadPoolExecutor(max_workers=2) as pool:
                    [lease] = [r for r in pool.map(claim, ("browser", "desktop")) if r is not None]
                with signed(owner):
                    portal.call(partial(async_resume.commit_resume, lease, session_id=sid,
                                        tenant_id=owner.tid, user_id=owner.uid, workspace_id="demo"))
                async_resume.finish_resume(lease, completed=True)
                owner.call(f"sessions/{sid}/async-completions/{key}/continued")
                owner.call(f"sessions/{sid}/async-completions/read")
            else:
                # can_continue records the original result's capability. The durable
                # continuation_status and the claim check govern subsequent clicks.
                assert card["continuation_status"] == "continued"
                with signed(owner), pytest.raises(ValueError, match="already_continued"):
                    async_resume.claim_resume(session, key, "after-restart", station_actor=principal(owner))
            assert before == [records_digest(p) for p in (rig.station, rig.gateway)]
    assert rig.count("submitTool") == 2


def test_notice_rechecks_the_same_event_after_protection_commits(rig, monkeypatch):
    """The event cursor can pass a sealed result before the second transaction."""
    from threading import Event

    rig.remote = "completed"
    with rig.server() as s:
        owner = s.owner()
        key, sid = bind(s, owner, rig)
        portal = s.client().portal
        store = rig.svc.store
        confirm, deliver = store._confirm, completions.deliver
        scanned, retried = Event(), Event()
        page = completions._page(rig.svc, 0)

        async def observe(service, execution):
            try:
                await deliver(service, execution)
            finally:
                (retried if scanned.is_set() else scanned).set()

        def between_commits(entry):
            nonlocal watcher
            watcher = portal.start_task_soon(completions.notify_sessions, rig.svc)
            assert scanned.wait(5)
            assert owner.get("async-completions")["events"] == []
            confirm(entry)

        monkeypatch.setattr(completions, "deliver", observe)
        monkeypatch.setattr(store, "_confirm", between_commits)
        watcher = None
        try:
            # Publish the same final row through the real checkpoint writer.
            # Confirming it never creates a new station_event row.
            with store.change(key):
                pass
            assert completions._page(rig.svc, 0) == page
            assert retried.wait(6)
        finally:
            if watcher:
                watcher.cancel()
        path = "async-completions?session_id=" + sid
        [event] = owner.get(path)["events"]
        assert event["identifier"] == key and event["delivery_status"] == "delivered"
        portal.call(completions.deliver, rig.svc, key)
        assert [e["id"] for e in owner.get(path)["events"]] == [event["id"]]
        assert len(rig.sent) == 1


def test_deliver_resume_once_current_owner_only(rig, monkeypatch):
    rig.remote = "completed"
    with rig.server() as s:
        owner = s.owner()
        owner.create("other@example.test")
        peer = s.web("other@example.test")
        key, sid = bind(s, owner, rig)
        portal = s.client().portal
        assert completions._page(rig.svc, 0)[0][1] == key
        before = [records_digest(p) for p in (rig.station, rig.gateway)]
        with monkeypatch.context() as p:
            p.setattr(completions, "_busy", lambda sid: True)
            with pytest.raises(completions._Busy):
                portal.call(completions.deliver, rig.svc, key)
        assert owner.get("async-completions")["events"] == []
        portal.call(completions.deliver, rig.svc, key)
        portal.call(completions.deliver, rig.svc, key)
        [event] = owner.get("async-completions?unread_only=true")["events"]
        assert event["identifier"] == key and event["can_continue"] and "task_context" not in event
        assert event["delivery_status"] == "delivered"
        assert peer.get("async-completions?session_id=" + sid)["events"] == []
        peer.call(f"async-completions/{event['id']}/read", status=404)
        peer.call(f"sessions/{sid}/async-completions/read", status=404)
        peer.call(f"sessions/{sid}/async-completions/{key}/continued", status=404)
        assert site_identity.job_owner.get() is None
        with signed(owner):
            s0 = portal.call(SessionManager.get, sid)
        assert len([m for m in s0.messages if m.presentation == "async_completion"]) == 1
        assert site_history.list_outcome(s0, "blocked") == "completed"
        with pytest.raises(ValueError):
            async_resume.claim_resume(s0, key, "bad", station_actor=principal(peer))
        auth = principal(owner)
        with signed(owner):
            scope = async_resume.claim_resume(s0, key, "next", station_actor=auth)
        context = json.loads(async_resume.resume_context_json(scope))
        assert context["task"]["message_id"] == "original"
        assert context["station_output"]["data"] == {"sum": 11}
        assert "已读取本站结构化结果" in context["file_access"]
        with signed(owner), pytest.raises(ValueError, match="already_claimed"):
            async_resume.claim_resume(s0, key, "duplicate", station_actor=auth)
        token = async_resume.active_resume.set(scope)
        try:
            with pytest.raises(PermissionError):
                async_resume.assert_submission_allowed("job-protocol-mcp", "submit_job")
        finally:
            async_resume.active_resume.reset(token)
        with signed(owner):
            portal.call(partial(async_resume.commit_resume, scope, session_id=sid,
                               tenant_id=owner.tid, user_id=owner.uid, workspace_id="demo"))
        async_resume.finish_resume(scope, completed=True)
        owner.call(f"sessions/{sid}/async-completions/{key}/continued")
        owner.call(f"sessions/{sid}/async-completions/read")
        portal.call(completions.deliver, rig.svc, key)
        assert not owner.get("async-completions?unread_only=true")["events"]
        assert owner.get("async-completions")["events"][0]["continuation_status"] == "continued"
        assert rig.count("submitTool") == 1
        assert before == [records_digest(p) for p in (rig.station, rig.gateway)]


@pytest.mark.parametrize("state", ["failed", "cancelled"])
def test_unsuccessful_job_is_a_notification_without_continuation(rig, state):
    rig.remote = state
    with rig.server() as s:
        owner = s.owner()
        key, sid = bind(s, owner, rig)
        s.client().portal.call(completions.deliver, rig.svc, key)
        [event] = owner.get("async-completions")["events"]
        assert event["status"] == state and not event["can_continue"]
        with signed(owner), pytest.raises(ValueError, match="result_unavailable"):
            async_resume.claim_resume(s.client().portal.call(SessionManager.get, sid),
                                      key, "bad", station_actor=principal(owner))


def test_provider_tool_calls_use_only_the_owning_station_session_and_budget(rig):
    """P4-B-4 adapter check. Synthetic provider responses, real site admission and ledger."""
    import httpx

    from test_compute import call, config, data
    from tcode_agent.mcp.agent_integration import MCPTool
    from tcode_agent.mcp.manager_auto import MCPManager
    from tcode_agent.mcp.site_targets import turn_catalog
    from tcode_agent.providers.base import ChatMessage, ToolDefinition
    from tcode_agent.providers.openai import OpenAIProvider
    from tcode_agent.server.compute import chat
    from tcode_agent.tools.base import ToolContext

    async def submit(user, sid, provider, values):
        context = ToolContext(sid, "turn", "build", None)
        origin = dict(session_id=sid, request_id="same-turn-id")
        turn = chat.catalog(principal(user), origin, [])
        active = async_resume.active_origin.set(origin)
        token = turn_catalog.set(turn)
        try:
            tools = await MCPManager.get_tools()

            def adapter(method):
                definition = tools["mcp_job-protocol-mcp_" + method]
                return MCPTool(definition["server"], definition["tool"], definition["description"],
                               definition["inputSchema"], definition["_meta"])

            info = await adapter("describe_target_tool").execute({"input": {}}, context)
            [target] = json.loads(info.output)["tools"]
            tool = adapter("submit_job")
            definition = ToolDefinition(tool.id, "submit", tools[tool.id]["inputSchema"])
            key = f"test-only-{provider}"

            def fixture(request):
                assert request.url.host == f"{provider}.test"
                assert request.headers["authorization"] == "Bearer " + key
                assert json.loads(request.content)["tools"][0]["function"]["name"] == tool.id
                args = {k: target[k] for k in ("target_server", "target_tool")}
                fn = dict(name=tool.id, arguments=json.dumps({"input": dict(args, numbers=values)}))
                reply = dict(role="assistant", content="", tool_calls=[dict(id="call", type="function", function=fn)])
                return httpx.Response(200, json=dict(id="reply", object="chat.completion", model="same", created=1,
                    choices=[dict(index=0, message=reply, finish_reason="tool_calls")]))

            async with httpx.AsyncClient(transport=httpx.MockTransport(fixture), trust_env=False) as client:
                model = OpenAIProvider(key, f"https://{provider}.test/v1", "same", http_client=client,
                                       max_retries=0, use_env_key=False)
                response = await model.chat([ChatMessage("user", json.dumps(values))], tools=[definition])
            [action] = response.tool_calls
            assert action["function"]["name"] == tool.id
            args = json.loads(action["function"]["arguments"])
            result = await tool.execute(args, context)
            assert result.metadata.get("accepted_async"), result.output
            again = await tool.execute(args, context)
            assert again.metadata["execution_id"] == result.metadata["execution_id"]
            return result.metadata["execution_id"]
        finally:
            turn_catalog.reset(token)
            async_resume.active_origin.reset(active)

    rig.cfg = config(rig.home, per_user=1)
    rig.setup()
    rig.remote = "completed"
    with rig.server() as s:
        owner = s.owner()
        owner.create("peer@example.test")
        peer = s.web("peer@example.test")
        accepted = []
        for user, provider, values in [(owner, "private", [7, 4]), (peer, "station", [19, 3])]:
            _, sid = start(s, user)
            with signed(user):
                job = s.client().portal.call(submit, user, sid, provider, values)
            assert call(user, "jobs", data(user, "extra"), 429)["reason_code"] == "capacity_exceeded"
            accepted.append(job)
        assert accepted[0] != accepted[1] and rig.held() == 2
        rig.tick(12)
        assert rig.count("submitTool") == len(rig.jobs()) == len(rig.usage()) == 2
        assert rig.held() == 0
        for user, execution, other, total in [(owner, *accepted, 11), (peer, *reversed(accepted), 22)]:
            result = call(user, "jobs/" + execution)
            assert result["target_id"] == "numbers" and result["result"] == {"sum": total}
            call(user, "jobs/" + other, status=404)
        assert "test-only-" not in json.dumps(rig.jobs())
        rig.trace("two-provider-adapters")


def test_real_submit_tool_and_job_in_same_session_keep_one_station_timeline(rig):
    from tcode_agent.runtime.task_runtime import TaskRuntimeStore

    rig.remote = "completed"
    with rig.server() as s:
        owner = s.owner()
        owner.create("peer@example.test")
        peer = s.web("peer@example.test")
        key, sid = bind(s, owner, rig)
        portal = s.client().portal
        with signed(owner):
            session = portal.call(SessionManager.get, sid)
        # A previously saved submit call also advertised the execution ID as a
        # tracker alias. It must not compete with the canonical station job.
        TaskRuntimeStore.record_event(
            runtime_id="tool:" + sid + ":old", runtime_kind="agent_tool", status="waiting_external",
            source="mcp", session_id=sid, workdir=session.workdir, external_id="call_old",
            metadata={"result_metadata":{"execution_id":key, "identifier":key, "accepted_async":True}},
        )
        assert len(TaskRuntimeStore.find_by_reference(key, workdir=session.workdir)) == 2
        portal.call(completions.deliver, rig.svc, key)
        path = f"runtime/jobs/{key}?workspace_id=demo&session_id={sid}&tracker_identifier={key}"
        detail = owner.get(path)["job"]
        assert detail["external_id"] == key and detail["status"] == "completed"
        assert detail["metadata"]["site_timeline"]
        assert peer.client.get("/api/" + path, headers=peer.headers).status_code == 404
        with signed(owner):
            session = portal.call(SessionManager.get, sid)
        summary = TaskRuntimeStore.summary_for_session(sid, workdir=session.workdir, session_metadata=session.metadata)
        assert summary["active_counts"]["waiting_external"] == 0
        assert summary["counts"]["queued"] == 0


def test_revocation_prevents_resume_and_result_commit(rig):
    rig.remote = "completed"
    with rig.server() as s:
        owner = s.owner()
        key, sid = bind(s, owner, rig)
        portal = s.client().portal
        portal.call(completions.deliver, rig.svc, key)
        auth = principal(owner)
        with signed(owner):
            session = portal.call(SessionManager.get, sid)
            scope = async_resume.claim_resume(session, key, "first", station_actor=auth)
            try:
                set_target(rig.home, members={})
                with pytest.raises(ValueError, match="原任务结果"):
                    portal.call(partial(async_resume.commit_resume, scope, session_id=sid,
                                        tenant_id=owner.tid, user_id=owner.uid, workspace_id="demo"))
            finally:
                async_resume.finish_resume(scope, completed=False)
            with pytest.raises(ValueError, match="原任务结果"):
                async_resume.claim_resume(session, key, "later", station_actor=auth)
        [event] = owner.get("async-completions")["events"]
        assert event["continuation_status"] != "continued"


@pytest.mark.parametrize("cold", [False, True])
def test_hidden_workspace_receipts_wait_for_restore_even_after_read_all(rig, monkeypatch, cold):
    from tcode_agent.server import workdirs

    rig.remote = "completed"
    with rig.server() as s:
        owner = s.owner()
        key, sid = bind(s, owner, rig)
        s.client().portal.call(completions.deliver, rig.svc, key)
        [event] = owner.get("async-completions?unread_only=true")["events"]
        ctx = workdirs.WorkspaceContext(owner.tid, owner.uid, "demo")
        with monkeypatch.context() as m:
            if cold:
                m.setattr(SessionManager, "_loaded", False)
            assert owner.get("async-completions")["events"][0]["id"] == event["id"]
            workdirs.set_workspace_state(s.root, ctx, "deleted")
            assert owner.get("async-completions") == {"events": [], "unread_count": 0}
            assert not owner.get("async-completions?session_id=" + sid)["events"]
            owner.call(f"async-completions/{event['id']}/read", status=404)
            assert not owner.call("async-completions/read-all")["changed"]
        owner.call(f"sessions/{sid}/async-completions/read", status=404)
        owner.call(f"sessions/{sid}/async-completions/{key}/continued", status=404)
        workdirs.set_workspace_state(s.root, ctx, "active")
        [restored] = owner.get("async-completions?unread_only=true")["events"]
        assert restored["id"] == event["id"]
        assert owner.call("async-completions/read-all")["changed"] == 1


def test_no_delivery_to_a_deleted_or_replaced_origin(rig):
    rig.remote = "completed"
    with rig.server() as s:
        owner = s.owner()
        key, sid = bind(s, owner, rig)
        with signed(owner):
            s.client().portal.call(SessionManager.mutate, sid, lambda session: session.messages.clear())
        s.client().portal.call(completions.deliver, rig.svc, key)
        assert not owner.get("async-completions")["events"]


def test_continuation_admits_only_a_result_not_new_instructions_or_attachments():
    key = "exec-" + "e" * 32
    message = f"继续异步任务 {key}。"
    request = dict(message=message, async_continuation_id=key)
    assert completions.is_station_resume(request)
    assert completions.is_station_resume({"message": message})
    for extra in (dict(message=message + "\n重提"), dict(async_continuation_id="other"),
                  dict(site_attachments=[{}]), dict(selected_skills=["a"]), dict(site_task_proof="x")):
        assert not completions.is_station_resume({**request, **extra})
