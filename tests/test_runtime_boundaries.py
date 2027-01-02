"""Offline checks for turn recovery, session persistence and desktop decisions."""
import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from tcode_agent.harness.state.snapshot import missing_calls
from tcode_agent.runtime import fast_decisions as decisions
from tcode_agent.runtime.model_policy import ModelPolicyError, select_runtime_model
from tcode_agent.tools.base import ToolContext
from tcode_agent.tools.builtin.edit import EditTool


def test_recovery_does_not_replay_completed_or_duplicate_calls():
    pending = [{"call_id": "done"}, {"call_id": "next"}]
    checkpoint = {"pending_tool_calls": pending, "pending_tool_call": dict(pending[1])}
    assert missing_calls(checkpoint, has_result=lambda key: key == "done") == [pending[1]]


def test_read_only_delegation_respects_both_shell_and_team_restrictions():
    from tcode_agent.harness.turn import delegation
    from tcode_agent.message_context import request_denied_tools

    agent = SimpleNamespace(agent_info=SimpleNamespace(name="build", native=True))
    prompt = "请调用一次 task 分工，只允许 read，不要使用命令。"
    for text, direct in [(prompt, False), ("不要委派。" + prompt, True), ("只看文件，不要使用命令。", True)]:
        step = SimpleNamespace(tools=[SimpleNamespace(name="task")], browser_route=False, direct_only=False)
        turn = SimpleNamespace(iteration=2, user_message=text, engine=SimpleNamespace(agent=agent))
        delegation.prepare(turn, step)
        assert step.direct_only == direct and bool(step.tools) != direct
        messages = [SimpleNamespace(role="user", content=text), SimpleNamespace(role="tool", content="run a shell")]
        assert set(request_denied_tools(messages)) == {"exec", "bash", "process"}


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


def test_runtime_model_honors_backend_default_and_allowlist(monkeypatch):
    monkeypatch.delenv("TCODE_RUNTIME_MODEL_ALLOWLIST", raising=False)
    models = ["z/default", "deepseek-flash", "q/other"]
    assert select_runtime_model("custom", "", models, default_model=models[1]).model_id == models[1]
    assert select_runtime_model("custom", "", models).model_id == models[0]
    monkeypatch.setenv("TCODE_RUNTIME_MODEL_ALLOWLIST", "custom=q/other")
    assert select_runtime_model("custom", "", models).model_id == models[-1]
    with pytest.raises(ModelPolicyError):
        select_runtime_model("custom", "", models, default_model=models[0])
    with pytest.raises(ModelPolicyError):
        select_runtime_model("custom", models[1], models)
    with pytest.raises(ModelPolicyError):
        select_runtime_model("custom", "", models[:2])


def test_no_model_configured_does_not_target_a_local_service(monkeypatch):
    from tcode_agent.config.manager import ConfigManager
    from tcode_agent.providers.factory import create_provider
    monkeypatch.setattr(ConfigManager, "load", lambda *a, **k: {})
    monkeypatch.setattr(ConfigManager, "_config_view", lambda: {})
    monkeypatch.setattr(ConfigManager, "get_model", lambda: "")
    assert not ConfigManager.resolve_model_selection()["model_id"]
    with pytest.raises(ValueError, match="尚未配置模型"):
        create_provider()


def test_short_output_requires_model_opt_in_and_local_chat_protocol():
    from dataclasses import replace
    from tcode_agent.research.analysis_provider import Model

    spec = {}
    provider = {"npm": "@ai-sdk/openai-compatible", "options": {"apiMode": "chat"},
                "models": {"same": spec}}
    model = Model("renamed/same", "test", "http://localhost", None, {"provider": {"renamed": provider}})
    assert not model.history_options(512)
    original = Model("local-qwen/qwen4-35b-a3b", "test", "http://localhost", None,
                     {"provider": {"local-qwen": {**provider, "models": {"qwen4-35b-a3b": {}}}}})
    assert not original.history_options(512)
    spec["shortOutput"] = {"maxTokens": 700, "enableThinking": False}
    assert model.history_options(700) == {"extra_body": {"chat_template_kwargs": {"enable_thinking": False}}}
    assert replace(model, endpoint="http://192.168.0.8").history_options(512)
    assert not replace(model, endpoint="https://api.example.com").history_options(512)
    assert not replace(model, endpoint="https://8.8.8.8").history_options(512)
    assert not replace(model, ref="renamed/other").history_options(512)
    assert not model.history_options(701)
    for invalid in (None, {}, True, {"maxTokens": True, "enableThinking": False},
                    {"maxTokens": 1024, "enableThinking": "true"},
                    {"maxTokens": 1024, "enableThinking": False, "headers": {}}):
        assert not replace(model, config={"provider": {"renamed": {
            **provider, "models": {"same": {"shortOutput": invalid}}}}}).history_options(512)
    for options in (
        {"apiMode": "responses"},
        {"apiMode": "chat", "webModelService": True},
        {},
    ):
        provider["options"] = options
        assert not model.history_options(512)
