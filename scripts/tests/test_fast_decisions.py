"""Decision routing, concurrent veto and settings. No credentials or external HTTP."""
import asyncio
import json
from types import SimpleNamespace as NS

import httpx
import pytest
from fastapi import HTTPException

from tcode_agent.harness.prompt_builder import AgentPromptBuilder
from tcode_agent.runtime import fast_decisions as fd
from tcode_agent.server import config_files, desktop_models as settings
from tcode_agent.providers.base import ChatResponse
from tcode_agent.types import Usage


def agent(tmp_path, chat):
    return NS(provider=NS(provider_id="deepseek", model_ref="deepseek/deepseek-v4-flash"),
              workdir=str(tmp_path), total_usage=Usage(), _prompt_builder=NS(_provider_chat=chat))


@pytest.fixture
def config(tmp_path, monkeypatch):
    path = tmp_path / "tcode.json"
    path.write_text(json.dumps({"model": "deepseek/deepseek-v4-flash", "vision_model": "kimi/kimi-k2.6",
                                "provider": {}, "existing": {"keep": True}}))
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    monkeypatch.setenv("TCODE_DESKTOP_TEST_INSTANCE", "1")
    monkeypatch.setenv("TCODE_CONFIG_ROOT", str(tmp_path))
    monkeypatch.delenv(settings.secret_name("jev-test"), raising=False)
    monkeypatch.setattr(settings.ServerState, "get_workdir", lambda: str(tmp_path))
    # Exercise the same merge, reload and per-task snapshots as the desktop,
    # without loading plugins or changing the process-wide config cache.
    class LocalConfig(fd.ConfigManager):
        @classmethod
        def reload(cls, workdir=None, *, emit=False):
            return super().reload(workdir, emit=False)

    for module in (fd, settings, config_files):
        monkeypatch.setattr(module, "ConfigManager", LocalConfig)
    LocalConfig.reload(str(tmp_path))
    return path


def service(protocol="typesafe"):
    return {"id": "jev-test", "kind": "decision", "name": "Jev", "protocol": protocol,
            "base_url": fd.ENDPOINTS[protocol][0],
            "models": ["typesafe/jev-1.14" if protocol == "openrouter" else "jev-latest"]}


@pytest.mark.parametrize("case", ["configured", "missing", "mismatch"])
def test_cloned_worker_preserves_only_an_exact_configured_model_identity(case):
    from tcode_agent.providers.factory import clone_provider
    from tcode_agent.providers.openai import OpenAIProvider

    async def run():
        provider = OpenAIProvider(api_key="unused", base_url="http://127.0.0.1:1/v1",
                                  model="deepseek-v4-flash", api_mode="responses", session_id="parent")
        if case != "missing":
            provider.provider_id = "deepseek"
            provider.model_ref = "deepseek/" + ("other" if case == "mismatch" else provider._model)
        child = clone_provider(provider)
        try:
            assert child is not provider and child._client is not provider._client
            assert child._session_id is None and child.api_mode == provider.api_mode
            if case == "configured":
                assert (child.provider_id, child.model_ref) == (provider.provider_id, provider.model_ref)
                assert fd.primary_options(child)["extra_body"]["thinking"] == {"type": "disabled"}
            else:
                assert not getattr(child, "model_ref", None) and not fd.primary_options(child)
        finally:
            await child.close()
            await provider.close()
    asyncio.run(run())


def test_short_default_is_the_same_provider(config, monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "unused")
    async def chat(**kwargs):
        assert kwargs["_desktop_provider"] is a.provider and kwargs["_desktop_stage"] == "fast_decision"
        assert kwargs["api_mode"] == "chat_completions" and kwargs["extra_body"]["thinking"]["type"] == "disabled"
        assert [m.role for m in kwargs["messages"]] == ["system", "user"]
        assert all(not m.images for m in kwargs["messages"]) and kwargs["tools"] == []
        assert json.loads(kwargs["messages"][1].content) == {"title": "Page"}
        return ChatResponse(content='{"done":0,"replan":0.05}', finish_reason="stop", usage={
            "prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60})
    a = agent(config.parent, chat)
    assert not asyncio.run(fd.should_stop(a, {"title": "Page"}))
    assert a.total_usage == Usage(50, 10, 60)


@pytest.mark.parametrize("protocol", ["typesafe", "openrouter"])
def test_save_switch_probe_reset_and_clear(config, monkeypatch, protocol):
    calls = []
    spec = service(protocol)
    original = httpx.AsyncClient

    def handle(request):
        calls.append(request)
        body = json.loads(request.content)
        assert str(request.url) == "".join(fd.ENDPOINTS[protocol])
        assert request.headers["authorization"] == "Bearer local-only"
        assert set(body) == {"model", "state", "questions"}
        assert body["model"] == spec["models"][0]
        answers = {k: {"type": "noul", "noul": 0.98 if k == "done" else 0.02} for k in body["questions"]}
        assert all(q["type"] == "noul" for q in body["questions"].values())
        return httpx.Response(200, json={"model": body["model"], "answers": answers,
                                         "usage": {"prompt_tokens": 45, "completion_tokens": 2, "total_tokens": 47}})

    def client(**kwargs):
        assert kwargs["follow_redirects"] is False
        return original(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(fd.httpx, "AsyncClient", client)
    records = []

    async def record(value):
        records.append(value)

    a = agent(config.parent, None)
    a._prompt_builder = AgentPromptBuilder(a)
    monkeypatch.setattr(a._prompt_builder, "_record_model_call", record)

    async def run():
        with pytest.raises(HTTPException):
            await settings.model_settings({**spec, "action": "save"})
        response = await settings.model_settings({**spec, "action": "save", "api_key": "local-only"})
        assert response["default_decision"] == "desktop-jev-test/" + spec["models"][0]
        assert response["services"][0]["key_saved"]
        assert "local-only" not in config.read_text() + repr(response) + repr(fd.configured_jev(a.workdir))
        assert not calls
        assert (await settings.model_settings({**spec, "action": "test"}))["ok"]
        assert await fd.should_stop(a, {"visible": ["Settings"]})
        assert len(calls) == 2 and json.loads(json.loads(calls[1].content)["state"]) == {"visible": ["Settings"]}
        assert [r["status"] for r in records] == ["requested", "completed"]
        assert all(r["stage"] == "fast_decision" and r["provider"] == "Jev" for r in records)
        assert records[-1]["requested_model"] == records[-1]["reported_model"] == spec["models"][0]
        assert a.total_usage == Usage(45, 2, 47)
        assert "local-only" not in repr(records) and "Settings" not in repr(records)
        reset = await settings.model_settings({"action": "reset_decision"})
        assert reset["default_decision"] == "" and fd.configured_jev(a.workdir) is None
        await settings.model_settings({**spec, "action": "default"})
        assert fd.configured_jev(a.workdir).protocol == protocol
        await settings.model_settings({**spec, "action": "save", "api_key": ""})
        assert fd.configured_jev(a.workdir) is None
        raw = json.loads(config.read_text())
        assert (raw["model"], raw["vision_model"], raw["provider"], raw["existing"]) == (
            "deepseek/deepseek-v4-flash", "kimi/kimi-k2.6", {}, {"keep": True})
    asyncio.run(run())


@pytest.mark.parametrize("invalid", [
    {"base_url": "https://example.org/v1"}, {"base_url": "http://localhost/v1"},
    {"protocol": "openai_compatible"}, {"models": ["non-jev"]}, {"models": ["typesafe/jev-latest"]},
    {"kind": "chat"}, {"kind": "embedding"},
])
def test_decision_endpoint_and_protocol_are_pinned(invalid):
    with pytest.raises(HTTPException):
        settings.validate_service({**service(), **invalid})


@pytest.mark.parametrize("protocol", ["typesafe", "openrouter"])
def test_real_desktop_selection_with_distinct_workspace_and_existing_task(config, monkeypatch, protocol):
    root = config.parent
    workdir = root / "work"
    workdir.mkdir()
    spec = service(protocol)
    (workdir / "tcode.json").write_text(json.dumps({
        "decision_model": "typesafe/jev-latest", "desktop_model_services": {"jev-test": {"base_url": "https://other.example"}}
    }))
    monkeypatch.setattr(settings.ServerState, "get_workdir", lambda: str(workdir))
    monkeypatch.setenv("TYPESAFE_API_KEY", "unused")
    before = fd.ConfigManager.reload(str(workdir))
    assert fd.configured_jev(str(workdir)) is None
    asyncio.run(settings.model_settings({**spec, "action": "save", "api_key": "local-only"}))
    with fd.ConfigManager.bind_snapshot("old", before, workdir=str(workdir)):
        assert fd.configured_jev(str(workdir)) is None
    current = fd.ConfigManager.reload(str(workdir))
    with fd.ConfigManager.bind_snapshot("new", current, workdir=str(workdir)):
        selected = fd.configured_jev(str(workdir))
        assert selected.protocol == protocol and selected.model == spec["models"][0]
        assert selected.key == "local-only"
    asyncio.run(settings.model_settings({"action": "reset_decision"}))
    # A task with an older snapshot cannot keep sending to a disabled service.
    with fd.ConfigManager.bind_snapshot("new", current, workdir=str(workdir)):
        assert fd.configured_jev(str(workdir)) is None
    assert fd.configured_jev(str(workdir)) is None


def test_no_workspace_opt_in_or_remote_override(monkeypatch, config):
    monkeypatch.setenv("TYPESAFE_API_KEY", "local-only")
    cfg = {"decision_model": "typesafe/jev-latest"}
    monkeypatch.setattr(fd.ConfigManager, "get_config_copy", lambda: cfg)
    assert fd.configured_jev(str(config.parent)) is None
    config.write_text(json.dumps(cfg))
    assert fd.configured_jev(str(config.parent)).protocol == "typesafe"
    cfg["provider"] = {"typesafe": {"options": {"baseURL": "https://other.example"}}}
    config.write_text(json.dumps(cfg))
    with pytest.raises(ValueError):
        fd.configured_jev(str(config.parent))
    monkeypatch.delenv("TCODE_DESKTOP_MANAGED")
    assert fd.configured_jev(str(config.parent)) is None


@pytest.mark.parametrize("reply", [
    '{"a":1,"a":0}', '{"a":0,"extra":0}', '{"a":false}', '{"a":1.1}', '{"a":-1}', '{"a":NaN}',
    '{"a":"0"}', '[]', 'null', 'not json',
])
def test_invalid_scores_do_not_approve(config, reply):
    async def chat(**kwargs):
        return ChatResponse(content=reply)
    with pytest.raises(ValueError):
        asyncio.run(fd.decide(agent(config.parent, chat), {"title": "Page"}, {"a": "Ready?"}))


@pytest.mark.parametrize("evidence", [
    "password=example", "验证码", "user@example.com", "https://example.com/?id=123", "x" * 3001,
])
def test_no_sensitive_or_oversized_judgement_context(config, evidence):
    async def chat(**kwargs):
        pytest.fail("unexpected decision request")
    with pytest.raises(ValueError):
        asyncio.run(fd.should_stop(agent(config.parent, chat), {"visible": [evidence]}))


def test_previously_configured_service_without_key_cannot_silently_use_another(config, monkeypatch):
    spec = service()
    asyncio.run(settings.model_settings({**spec, "action": "save", "api_key": "local-only"}))
    monkeypatch.delenv(settings.secret_name(spec["id"]))
    monkeypatch.setenv("TYPESAFE_API_KEY", "unrelated")

    async def chat(**kwargs):
        pytest.fail("a missing saved credential must stop this judgement")
    with pytest.raises(ValueError):
        asyncio.run(fd.should_stop(agent(config.parent, chat), {"visible": ["Page"]}))


@pytest.mark.parametrize("veto", [True, False, "fails", "cancel"])
def test_overlapping_check_cancels_proposal_on_veto_or_stop(veto):
    async def run():
        started, finished, allowed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def proposal():
            started.set()
            try:
                await allowed.wait()
                return "draft"
            finally:
                finished.set()

        async def check():
            await started.wait()
            if veto == "fails":
                raise TimeoutError
            if not veto:
                allowed.set()
            if veto == "cancel":
                await allowed.wait()
            return veto

        result = asyncio.create_task(fd.plan_while_checking(proposal, check))
        if veto == "cancel":
            await started.wait()
            result.cancel()
            with pytest.raises(asyncio.CancelledError):
                await result
        elif veto == "fails":
            with pytest.raises(TimeoutError):
                await result
        else:
            assert await result == (None if veto else "draft")
        assert finished.is_set()
    asyncio.run(asyncio.wait_for(run(), timeout=2))
