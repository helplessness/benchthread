"""Offline checks for turn recovery, session persistence and desktop decisions."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from tcode_agent.harness.model.invocation import call_with_guidance
from tcode_agent.harness.state.snapshot import missing_calls
from tcode_agent.runtime import fast_decisions as decisions
from tcode_agent.runtime.model_policy import PREFERRED_MODEL, select_runtime_model
from tcode_agent.session import store_sqlite
from tcode_agent.session.events import SessionEventIntegrityError, SessionEventStore
from tcode_agent.tools.base import ToolContext
from tcode_agent.tools.builtin.edit import EditTool
from tcode_agent.tools.path_policy import WorkspacePathDecision, write_mode_after_read
from tcode_agent.types import Message, ToolCall, ToolState


def test_finished_response_survives_simultaneous_guidance_outage(monkeypatch):
    monkeypatch.setenv("TCODE_STEER_MODEL_INTERRUPT_ENABLED", "1")
    port = SimpleNamespace(wait_for_steer=AsyncMock(side_effect=OSError("offline")))
    agent = SimpleNamespace(_guidance_port=port, provider=SimpleNamespace(stream_cancel_mode="cancel"))
    reply = ("done", None, None)
    engine = SimpleNamespace(agent=agent, _call_llm_with_timeout=AsyncMock(return_value=reply),
                             _llm_call_timeout_seconds=lambda **kwargs: 5)
    result = asyncio.run(call_with_guidance(engine, [], iteration=1, turn_id="t", stream_message_id="m"))
    assert result == (reply, [])
    engine._call_llm_with_timeout.assert_awaited_once()
    port.wait_for_steer.assert_awaited_once()


def test_recovery_does_not_replay_completed_or_duplicate_calls():
    pending = [{"call_id": "done"}, {"call_id": "next"}]
    checkpoint = {"pending_tool_calls": pending, "pending_tool_call": dict(pending[1])}
    assert missing_calls(checkpoint, has_result=lambda key: key == "done") == [pending[1]]


def test_file_reply_recovery_requires_unchanged_readbacks_and_no_new_tools(tmp_path):
    from tcode_agent.server import goal_file_repair

    root = tmp_path.resolve()
    session = SimpleNamespace(id="s", workdir=str(root), metadata={})
    goal = dict(id="g", objective="读取 input.csv ，写入 output.csv ，写完后完整回读并核查。",
                criteria="", run_ids=["original"])
    meta = dict(internal=True, purpose="goal_continuation", goal_id="g", goal_round_id="original",
                goal_revision=1, goal_guidance_version=0)
    messages = [Message("user", goal["objective"], id="initial", metadata=meta)]
    (root / "input.csv").write_text("quantity\n2\n")
    (root / "output.csv").write_text("total\n4\n")
    for key, name, path, body in [
        ("source", "read", "input.csv", "1: quantity\n2: 2"),
        ("create", "write", "output.csv", "ok"),
        ("check", "read", "output.csv", "1: total\n2: 4"),
    ]:
        call = ToolCall(name, key, {"filePath": path})
        messages.append(Message("assistant", "", [call]))
        info = dict(sandbox=True, host_path=str(root / path), container_path="/workspace/" + path,
                    prefixOmitted=False, hasMore=False, truncated=False)
        messages.append(Message("tool", body, [ToolCall(name, key, call.arguments, ToolState.COMPLETED,
                                                       body, metadata=info)]))
    proof = asyncio.run(goal_file_repair.snapshot(session, goal, messages=messages))
    assert proof
    messages.extend([Message("user", "补交", id="retry", metadata=dict(meta, goal_round_id="reply")),
                     Message("assistant", "output.csv")])

    def current(history):
        return asyncio.run(goal_file_repair.still_current(session, goal, proof, history, "reply"))

    assert current(messages)
    assert not current(messages + [messages[2]])
    (root / "input.csv").write_text("quantity\n3\n")
    assert not current(messages)


def test_deleted_log_cache_rechecks_changed_bytes(tmp_path, monkeypatch):
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    store = SessionEventStore
    store.append(session_id="gone", event_type="session.deleted")
    verified = {}
    assert store.project_for_startup("gone", verified)["deleted"]
    assert verified["gone"]
    assert store.project_for_startup("gone", verified) == {"deleted": True}
    path = store.path_for("gone")
    path.write_bytes(path.read_bytes().replace(b"session.deleted", b"session.updated"))
    with pytest.raises(SessionEventIntegrityError):
        store.project_for_startup("gone", verified)


def test_failed_index_update_rolls_back_session_revision(tmp_path, monkeypatch):
    store = store_sqlite.SessionSQLiteStore
    root = str(tmp_path)
    before = {"id": "one", "messages": [{"role": "user", "content": "first"}]}
    revision = store.upsert(before, workdir=root)
    previous = store.get("one", workdir=root)
    assert previous["current_revision"] == revision

    def fail(message):
        raise RuntimeError("index unavailable")

    monkeypatch.setattr(store_sqlite, "_build_message_search_document", fail)
    with pytest.raises(RuntimeError, match="index unavailable"):
        store.upsert(dict(before, messages=[{"role": "user", "content": "second"}]), workdir=root)
    assert store.get("one", workdir=root) == previous


def test_conditional_create_needs_a_missing_read_for_current_guidance(tmp_path):
    path = "result.txt"
    decision = WorkspacePathDecision(path, tmp_path / path, path, path, "/workspace/" + path, True)
    meta = dict(internal=True, purpose="goal_continuation", goal_id="g", goal_round_id="r1",
                goal_revision=1, goal_guidance_version=1, goal_read_before_create=path)
    read = SimpleNamespace(tool_name="read", call_id="c", state="error", error="missing",
                           metadata={"relative_path": path, "read_error_kind": "not_found"})
    messages = [SimpleNamespace(role="user", metadata=meta)]
    context = SimpleNamespace(messages=messages, extra={"request_id": "r1", "workdir": str(tmp_path)})
    assert write_mode_after_read(context, decision) == "read_required"
    messages.append(SimpleNamespace(role="tool", tool_calls=[read]))
    assert write_mode_after_read(context, decision) == "x"
    context.extra["request_id"] = "r2"
    messages.append(SimpleNamespace(role="user", metadata=dict(meta, goal_round_id="r2", goal_guidance_version=2)))
    assert write_mode_after_read(context, decision) == "read_required"


def test_edit_cannot_replace_existing_create_only_output(tmp_path):
    output = tmp_path / "result.csv"
    output.write_text("original")
    meta = dict(internal=True, purpose="goal_continuation", goal_id="g", goal_round_id="r",
                goal_read_before_create=output.name)
    context = ToolContext(session_id="s", message_id="m", agent="build", abort=asyncio.Event(),
                          extra={"request_id": "r", "workdir": str(tmp_path)},
                          messages=[SimpleNamespace(role="user", metadata=meta)])
    result = asyncio.run(EditTool().execute(
        {"filePath": output.name, "oldString": "original", "newString": "changed"}, context))
    assert output.read_text() == "original"
    assert result.error and result.metadata["goal_write_out_of_scope"]


def test_native_default_and_hosted_decision_options(monkeypatch):
    monkeypatch.delenv("TCODE_RUNTIME_MODEL_ALLOWLIST", raising=False)
    model = "desktop-local/deepseek-v4.1-flash"
    selected = select_runtime_model("tcode-native", "", [PREFERRED_MODEL, model], default_model=model)
    assert selected.model_id == model
    assert decisions.primary_options(SimpleNamespace(model_ref=model))["api_mode"] == "chat_completions"


@pytest.mark.parametrize("address", ["https://example.org:8800", "http://127.0.0.1:8800/other",
                                     "http://user@10.0.0.1:8800", "http://8.8.8.8:8800"])
def test_vjev_rejects_untrusted_addresses(address):
    with pytest.raises(ValueError):
        decisions.vjev_base(address)


def test_vjev_requires_explicit_goal_consent_and_sends_no_key(tmp_path, monkeypatch):
    model = "vjev-vision"
    service = dict(kind="decision", id="local", protocol="vjev", models=[model], base_url="http://localhost:8800")
    cfg = dict(decision_model="desktop-local/" + model, desktop_model_services={"local": service})
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    monkeypatch.setenv("TCODE_CONFIG_ROOT", str(tmp_path))
    monkeypatch.setenv("TCODE_DESKTOP_MODEL_LOCAL_KEY", "unused")
    monkeypatch.setattr(decisions.ConfigManager, "get_config_copy", lambda: cfg)
    config = tmp_path / "tcode.json"
    config.write_text(json.dumps(cfg))
    assert decisions.configured_jev(str(tmp_path), goal_rsi=True) is None
    service["goal_rsi"] = True
    config.write_text(json.dumps(cfg))
    backend = decisions.configured_jev(str(tmp_path), goal_rsi=True)

    async def post(client, url, **kwargs):
        assert url == "http://127.0.0.1:8800/v1/systemone"
        assert not client.trust_env and not client.follow_redirects
        assert kwargs["headers"] == {}
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "model": model, "answers": {"ok": {"type": "noul", "noul": 0.9}}, "usage": {"input_tokens": 3}})

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    response = asyncio.run(backend.chat(state="Ready", questions={"ok": "Ready?"}))
    assert json.loads(response.content) == {"ok": 0.9}
    assert response.usage == {"prompt_tokens": 3}
