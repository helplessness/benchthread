"""Portable offline contracts for native desktop grants. No user login or external endpoint."""
import asyncio
from contextlib import asynccontextmanager, closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

from tcode_agent.config.manager import ConfigManager
from tcode_agent.providers import ChatMessage, ToolDefinition, create_provider, clone_provider
from tcode_agent.providers import subscriptions as sub, codex, codex_subscription, client_catalog, go_profile
from tcode_agent.server.desktop_models import model_settings
from tcode_agent.server.state import ServerState


@pytest.fixture
def host(station, monkeypatch):
    root = station.parent / "host"
    root.mkdir()
    station.mkdir()
    monkeypatch.setenv("TCODE_CONFIG_ROOT", str(root))
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    monkeypatch.setenv("TCODE_GO_PROFILE", str(root / "legacy"))
    monkeypatch.setenv("TCODE_GO_CLI_DB", str(root / "login.db"))
    monkeypatch.setenv("TCODE_CODEX_BIN", str(root / "missing"))
    monkeypatch.setenv("PATH", str(root / "bin"))
    monkeypatch.setattr(ServerState, "_running", {})
    monkeypatch.setattr(ServerState, "_workdir", str(station))
    monkeypatch.setattr(client_catalog, "search_path", lambda: (root / "bin",))
    monkeypatch.setattr(ConfigManager, "_loaded", False)
    monkeypatch.setattr(ConfigManager, "_config", {})
    (root / "tcode.json").write_text(json.dumps({"model": "private/demo", "provider": {
        "private": {"npm": "openai", "options": {"baseURL": "https://invalid.invalid"}, "models": {"demo": {}}}
    }}))
    return root


async def action(name, kind, **options):
    return await model_settings(dict(action="subscription_" + name, source=kind,
                                     revision=sub.read_state().get("revision", ""), **options))


def test_discovery_checks_absolute_programs_only_and_never_inherits_consent(host, monkeypatch):
    folder = host / "bin"
    folder.mkdir()
    for name in ("opencode2", "kimi-code", "claude", "ollama"):
        exe = folder / (name + (".exe" if os.name == "nt" else ""))
        exe.write_text("never run")
        exe.chmod(0o700)
    monkeypatch.setattr(go_profile, "_login", lambda: pytest.fail("discovery read the login"))
    monkeypatch.setattr(codex_subscription, "server", lambda: pytest.fail("discovery launched Codex"))
    monkeypatch.setenv("TCODE_CODEX_BIN", "./codex")
    listing = asyncio.run(model_settings({"action": "list"}))
    sources = listing["subscriptions"]
    assert not sources["grants"] and sources["selected"] == ""
    assert {x["id"] for x in sources["clients"] if x["detected"]} == {
        sub.GO, "kimi", "claude", "local-ollama"}
    assert listing["default_chat"] == "private/demo"
    assert not sub.directory().exists()
    with pytest.raises(HTTPException):
        asyncio.run(action("inspect", sub.GO))
    with pytest.raises(HTTPException):
        asyncio.run(action("inspect", "claude", allow_read=True))
    with pytest.raises(HTTPException):
        asyncio.run(action("authorize", sub.CODEX, allow_inference=True, model="fake"))
    assert not sub.active()


async def _check_site_handoff(monkeypatch):
    """A catalog read never opts in. A failed switch keeps both stores intact."""
    from tcode_agent.server import desktop_inference as inference

    initial = sub.read_state()
    owner = SimpleNamespace(tenant_id="local", user_id="owner")
    ref = "site:" + "a" * 64
    query = dict(action="subscription_site_catalog", revision=initial["revision"],
                 session_id="main", workspace_id="lab", allow_read=True, official=True)
    pick = dict(query, action="subscription_site_select", ref=ref, confirm=True, epoch="")
    calls = []

    async def catalog(action, **params):
        assert action == "models" and params == {"official": True}
        calls.append(action)
        return [dict(official=True, models=[dict(ref=ref, official=True, binding="private", name="Lab")])]

    async def session(*_):
        return SimpleNamespace(metadata={})

    with monkeypatch.context() as patch, closing(sqlite3.connect(":memory:", check_same_thread=False)) as db:
        db.execute("CREATE TABLE messages (role,session_id,message_json)")
        db.executescript(inference._SCHEMA)
        commit_failure = False

        @contextmanager
        def store(*args, **kwargs):
            with db:
                yield db, "local", None
                if commit_failure and not kwargs.get("read_only"):
                    raise sqlite3.OperationalError("commit failed")

        patch.setattr(inference, "_inference_store", store)
        patch.setattr(inference, "_check_site_session", session)
        patch.setattr(inference, "_call", catalog)
        patch.setattr(inference.site, "available", lambda: True)
        with pytest.raises(HTTPException):
            await model_settings(query)
        for change in (dict(confirm=False), dict(revision="stale"), dict(epoch="old"),
                       dict(allow_read=False), dict(binding="spoofed"), dict(session_id="side-1", official=False)):
            with pytest.raises(HTTPException):
                await model_settings({**pick, **change}, actor=owner)
        with monkeypatch.context() as running:
            running.setattr(ServerState, "_running", {"another": True})
            with pytest.raises(HTTPException):
                await model_settings(pick, actor=owner)
        assert not calls
        preview = await model_settings(query, actor=owner)
        assert "private" not in json.dumps(preview) and ref in json.dumps(preview)
        with pytest.raises(HTTPException):
            await model_settings(dict(pick, ref="site:" + "b" * 64), actor=owner)

        def denied(_):
            raise OSError("cannot persist consent")

        with monkeypatch.context() as disk:
            disk.setattr(sub, "write_state", denied)
            with pytest.raises(HTTPException):
                await model_settings(pick, actor=owner)
        assert sub.read_state() == initial and inference._row(db, "local", "main") == ("", None)
        commit_failure = True
        with pytest.raises(HTTPException):
            await model_settings(pick, actor=owner)
        assert len(calls) == 4 and sub.read_state() == initial
        assert inference._row(db, "local", "main") == ("", None)
        commit_failure = False
        side = SimpleNamespace(id="side-one", workspace_id="lab", user_id="owner", tenant_id="local")
        with db:
            inference._save_choice(db, "local", side.id, "", {"ref": ref})
        with pytest.raises(HTTPException):
            await inference.check_side_choice(side, "stale")
        await inference.check_side_choice(side, initial["revision"])
        stage = await inference.restore_personal(owner, dict(workspace_id="lab", session_id=side.id))
        with stage():
            assert inference._row(db, "local", side.id)[1] is None
        assert sub.read_state() == initial


def test_two_steps_bind_go_account_and_revoke_does_not_fall_back(host, monkeypatch):
    from tcode_agent.providers import go_profile as go
    original = (host / "tcode.json").read_bytes()
    identity = ["a" * 64]
    meters = {key: {"percent": 9, "status": "ok", "resetsAt": "2030-01-01T00:00:00Z"} for key in go.METERS}
    info = {"chat": {"demo": {"name": "demo", "supports_images": True},
                     "small": {"name": "small", "supports_images": False}}, "embedding": {}, "decision": {}}
    monkeypatch.setattr(go, "inspect_account", lambda: (identity[0], meters, info))
    monkeypatch.setattr(go, "_login", lambda: go.Login("1" * 64, identity[0], "never-serialize-this"))
    monkeypatch.setattr(go, "_check_budget", lambda *_: (_ for _ in ()).throw(go.GoBlocked("no budget")))

    async def scenario():
        async def review():
            return (await action("inspect", sub.GO, allow_read=True))["review"]["ticket"]

        async def enable(ticket, confirm=True):
            return await action("authorize", sub.GO, ticket=ticket, model="demo", allow_inference=True,
                                balance_disabled=confirm)

        first = await review()
        assert not sub.active() and not sub.directory().exists()
        identity[0] = "b" * 64
        with pytest.raises(HTTPException):
            await enable(first)
        with pytest.raises(HTTPException):
            await enable(await review(), False)
        assert not sub.active()
        fresh = await review()
        active = await enable(fresh)
        assert active["default_chat"] == "opencode-go/demo"
        assert "never-serialize-this" not in json.dumps([sub.read_state(), active])
        assert identity[0] not in json.dumps(active)
        with pytest.raises(HTTPException):
            await enable(fresh)
        provider = create_provider(str(host.parent / "site"))
        snapshot = sub.read_state()
        meters["weekly"]["percent"] = 58
        assert (await action("live", sub.GO))["active_grant"]["meters"]["weekly"]["percent"] == 58
        assert sub.read_state() == snapshot
        before = snapshot["grants"][sub.GO]["profile"]
        with pytest.raises(HTTPException):
            await action("switch", sub.GO, model="small", confirm=True, balance_disabled=True)
        identity[0] = "c" * 64
        with pytest.raises(HTTPException):
            await action("switch", sub.GO, model="small", confirm=True)
        identity[0] = "b" * 64
        assert sub.read_state() == snapshot
        switched = await action("switch", sub.GO, model="small", confirm=True)
        assert switched["default_chat"] == "opencode-go/small"
        after = sub.read_state()["grants"][sub.GO]["profile"]
        assert before["balance_disabled_at"] == after["balance_disabled_at"]
        assert before["revision"] != after["revision"] and not after["spec"]["supports_images"]
        with pytest.raises(sub.SubscriptionBlocked):
            clone_provider(provider)
        with pytest.raises(HTTPException):
            await action("select", "")
        with pytest.raises(HTTPException):
            await model_settings({"action": "test"})
        await _check_site_handoff(monkeypatch)
        await action("revoke", sub.GO, confirm=True)
        assert sub.selected() == sub.PAUSED
        with pytest.raises(sub.SubscriptionBlocked):
            sub.require_normal()
        with pytest.raises(sub.SubscriptionBlocked):
            clone_provider(provider)
        await provider.close()
        restored = await action("select", "", confirm=True)
        assert restored["default_chat"] == "private/demo"
        assert not sub.active() and (host / "tcode.json").read_bytes() == original
    asyncio.run(scenario())


def test_go_auxiliary_is_explicit_bound_to_one_grant_and_does_not_renew_it(host, monkeypatch):
    go = go_profile
    owner = ["b" * 64]
    meters = {k: {"percent": 9, "status": "ok", "resetsAt": "2030-01-01T00:00:00Z"} for k in go.METERS}
    catalog = {"chat": {"task": {"name": "task", "supports_images": True}, "other": {"name": "other"}},
               "embedding": {"index": {}}, "decision": {"quick": {}}}
    monkeypatch.setattr(go, "inspect_account", lambda: (owner[0], meters, catalog))
    monkeypatch.setattr(go, "_login", lambda: go.Login("1" * 64, owner[0], "secret"))

    async def scenario():
        review = (await action("inspect", sub.GO, allow_read=True))["review"]
        initial = await action("authorize", sub.GO, ticket=review["ticket"], model="task",
                               allow_inference=True, balance_disabled=True)
        current = initial["subscriptions"]["grants"][sub.GO]
        assert current["auxiliary"] == {"embedding": ["index"], "decision": ["quick"]}
        assert not current["embedding"] and not current["decision"]
        first = sub.read_state()
        old = go.current_profile()
        choice = dict(embedding="index", decision="quick", confirm=True)
        for invalid in (dict(embedding="index", confirm=True), dict(choice, model="other"),
                        dict(choice, confirm=False), dict(choice, balance_disabled=True),
                        dict(choice, decision=True), dict(choice, embedding="not-in-plan")):
            with pytest.raises(HTTPException):
                await action("switch", sub.GO, **invalid)
        owner[0] = "c" * 64
        with pytest.raises(HTTPException):
            await action("switch", sub.GO, **choice)
        owner[0] = "b" * 64
        with monkeypatch.context() as patch:
            patch.setattr(ServerState, "_running", {"agent": True})
            with pytest.raises(HTTPException):
                await action("switch", sub.GO, **choice)
        assert sub.read_state() == first
        result = await action("switch", sub.GO, **choice)
        assert result["default_embedding"] == "index" and result["default_decision"] == "quick"
        assert result["default_chat"] == initial["default_chat"]
        active = go.current_profile()
        assert active.balance_disabled_at == old.balance_disabled_at and active.revision != old.revision
        with pytest.raises(HTTPException):
            await model_settings(dict(action="subscription_switch", source=sub.GO, model="other",
                                      confirm=True, revision=first.get("revision", "")))
        with pytest.raises(HTTPException):
            await action("switch", sub.GO, **choice)
        await action("switch", sub.GO, model="other", confirm=True)
        assert go.current_profile().embedding == "index" and go.current_profile().decision == "quick"
        del catalog["embedding"]["index"]
        cleared = await action("switch", sub.GO, embedding="", decision="", confirm=True)
        assert not cleared["embedding_enabled"] and not cleared["default_decision"]
        del catalog["chat"]["other"]
        live = (await action("live", sub.GO))["active_grant"]
        assert live["unavailable"] and live["blocked"]
        restored = await action("switch", sub.GO, model="task", confirm=True)
        assert not restored["subscriptions"]["grants"][sub.GO]["unavailable"]
        assert go.current_profile().balance_disabled_at == old.balance_disabled_at
        with monkeypatch.context() as patch:
            patch.setattr(time, "time", lambda: old.balance_disabled_at + go.CONFIRM_SECONDS + 1)
            with pytest.raises(HTTPException):
                await action("switch", sub.GO, embedding="", decision="quick", confirm=True)
        assert not go.current_profile().decision
    asyncio.run(scenario())


class OfflineServer:
    def __init__(self):
        self.calls = []
        self.queued = []
        self.plan = "plus"
        self.account = "workspace1"
        self.credits = False
        self.mode = "chatgpt"
        self.after_start = ""
        self.balance = "0"
        self.used = 12
        self.isolation = True
        self.allowed = True
        self.events = []

    async def call(self, method, params):
        self.calls.append((method, params))
        if method == "account/read":
            return {"account": {"type": self.mode, "email": "testperson@example.org", "planType": self.plan,
                                "workspaceName": "testperson@example.org"}}
        if method == "account/rateLimits/read":
            return {"accountId": self.account, "ordinaryUsageAllowed": self.allowed,
                    "rateLimits": {"primary": {"usedPercent": self.used, "windowDurationMins": 300,
                                               "resetsAt": int(time.time()) + 3500},
                                   "credits": {"hasCredits": self.credits, "unlimited": False, "balance": self.balance}}}
        if method == "model/list":
            return {"data": [{"model": "offline-model", "inputModalities": ["text", "image"], "isDefault": True},
                              {"model": "text-model", "inputModalities": ["text"]}]}
        if method == "thread/start":
            assert params["isolatedDynamicTools"] and params["ephemeral"] and params["environments"] == []
            assert params["allowProviderModelFallback"] is False
            if self.after_start:
                self.mode = self.after_start
            return {"thread": {"id": "t"}, "isolatedDynamicTools": self.isolation,
                    "model": params["model"], "modelProvider": "openai"}
        if method == "thread/inject_items":
            return {}
        assert method == "turn/start"
        return {"turn": {"id": "r"}}

    async def event(self):
        return self.events.pop(0)

    def emit(self, method, **params):
        msg = {"method": method, "params": {"threadId": "t", "turnId": "r", **params}}
        if method == "item/tool/call":
            msg["id"] = 132
        self.events.append(msg)


@pytest.fixture
def cli(host, monkeypatch):
    client = OfflineServer()

    @asynccontextmanager
    async def fake_server():
        yield client

    for module in (codex, codex_subscription):
        monkeypatch.setattr(module, "server", fake_server)
    return client


async def authorize_codex():
    review = (await action("inspect", sub.CODEX, allow_read=True))["review"]
    assert "testperson" not in json.dumps(review) and review["vision"] == ["offline-model"]
    return await action("authorize", sub.CODEX, allow_inference=True, ticket=review["ticket"], model="offline-model")


def test_inline_choice_checks_entitlement_without_renewing_or_spending(host, cli):
    async def scenario():
        await authorize_codex()
        provider = create_provider(str(host.parent / "site"))
        old = sub.current_profile()
        cli.used = 100
        assert (await action("live", sub.CODEX))["active_grant"]["blocked"]
        with pytest.raises(HTTPException):
            await action("switch", sub.CODEX, model="text-model", confirm=True)
        cli.used = 27
        cli.account = "other"
        with pytest.raises(HTTPException):
            await action("switch", sub.CODEX, model="text-model", confirm=True)
        cli.account = "workspace1"
        assert sub.current_profile() == old
        with sub.claim(old), pytest.raises(HTTPException):
            await action("switch", sub.CODEX, model="text-model", confirm=True)
        result = await action("switch", sub.CODEX, model="text-model", confirm=True)
        assert result["default_chat"] == "codex-chatgpt/text-model"
        assert old.expires == sub.current_profile().expires
        with pytest.raises(sub.SubscriptionBlocked):
            await provider.chat([ChatMessage("user", "stale")])
        state = sub.read_state()
        state["grants"][sub.CODEX]["profile"]["expires"] = time.time() - 10
        sub.write_state(state)
        n = len(cli.calls)
        for request in (action("switch", sub.CODEX, model="offline-model", confirm=True),
                        action("live", sub.CODEX)):
            with pytest.raises(HTTPException):
                await request
        assert len(cli.calls) == n
        assert not any(m == "turn/start" for m, _ in cli.calls)
    asyncio.run(scenario())


def test_codex_dynamic_tool_stops_for_host_and_replays_only_explicit_result(host, cli):
    async def scenario():
        await authorize_codex()
        assert not any(m == "turn/start" for m, _ in cli.calls)
        agent = create_provider(str(host.parent / "site"))
        worker = clone_provider(agent)
        assert isinstance(worker, codex.CodexProvider)
        tools = [ToolDefinition("host_read", "read sample", {"type": "object", "properties": {}})]
        messages = [ChatMessage("system", "host instructions"), ChatMessage("user", "read sample")]
        cli.emit("item/agentMessage/delta", itemId="intro", delta="Checking the source.")
        cli.emit("item/tool/call", callId="call_17", tool="host_read", arguments={})
        deltas = []
        first = await worker.chat(messages, tools, on_text_delta=deltas.append)
        assert worker.supports_text_delta_stream and deltas == [first.content] == ["Checking the source."]
        assert first.finish_reason == "tool_calls" and first.tool_calls[0]["id"] == "call_17"
        assert not cli.events and all(m != "thread/inject_items" for m, _ in cli.calls)
        messages.extend([ChatMessage("assistant", "", tool_calls=first.tool_calls),
                         ChatMessage("tool", "host approved result", tool_call_id="call_17")])
        cli.emit("item/started", item={"type": "agentMessage", "id": "n", "phase": "commentary"})
        cli.emit("item/agentMessage/delta", itemId="n", delta="Comparing results.")
        cli.emit("item/completed", item={"type": "agentMessage", "id": "n", "phase": "commentary",
                                         "text": "Comparing results."})
        cli.emit("item/completed", item={"type": "reasoning", "id": "hidden", "text": "private-test"})
        cli.emit("item/agentMessage/delta", itemId="msg", delta="complete")
        cli.emit("item/completed", item={"type": "agentMessage", "id": "msg", "text": "complete"})
        cli.emit("turn/completed", turn={"id": "r", "status": "completed"})
        deltas.clear()
        reply = await worker.chat(messages, tools, on_text_delta=deltas.append)
        assert deltas == [reply.content] == ["complete"] and reply.native_commentary == "Comparing results."
        items = next(params["items"] for m, params in cli.calls if m == "thread/inject_items")
        assert items[-1] == {"type": "function_call_output", "call_id": "call_17", "output": "host approved result"}
        assert items[-2]["name"] == "host_read"
        assert sum(m == "turn/start" for m, _ in cli.calls) == 2
        await action("revoke", sub.CODEX, confirm=True)
        with pytest.raises(sub.SubscriptionBlocked):
            await worker.chat(messages, tools)
    asyncio.run(scenario())


def test_codex_unverified_credits_changed_accounts_and_old_cli_never_start_a_turn(host, cli):
    async def scenario():
        cli.allowed = None
        with pytest.raises(HTTPException):
            await authorize_codex()
        cli.allowed = True
        await authorize_codex()
        provider = create_provider(str(host.parent / "site"))
        for field, value in (("plan", "team"), ("mode", "apiKey"), ("account", "workspace2"),
                             ("credits", True), ("isolation", False), ("balance", "1.2"), ("balance", "unknown"),
                             ("used", 100), ("allowed", False)):
            before = getattr(cli, field)
            setattr(cli, field, value)
            with pytest.raises(sub.SubscriptionBlocked):
                await provider.chat([ChatMessage("user", "never send")])
            setattr(cli, field, before)
        with pytest.raises(sub.SubscriptionBlocked):
            await provider.chat([ChatMessage("user", "screenshot", images=[{"url": "never send"}])])
        cli.after_start = "apiKey"
        with pytest.raises(sub.SubscriptionBlocked):
            await provider.chat([ChatMessage("user", "changed during thread startup")])
        assert not any(m == "turn/start" for m, _ in cli.calls)
    asyncio.run(scenario())


def test_review_expiry_stale_windows_and_revocation_never_retarget_a_running_step(host, cli, monkeypatch):
    from tcode_agent.server import go_settings
    from tcode_agent.providers import codex_server

    monkeypatch.setenv("OPENAI_API_KEY", "unused")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://invalid.invalid")
    monkeypatch.setenv("HTTPS_PROXY", "https://invalid.invalid")
    assert not {"OPENAI_API_KEY", "OPENAI_BASE_URL", "HTTPS_PROXY"} & codex_server.environment().keys()
    monkeypatch.setattr(codex_server, "cli_path", lambda _: Path("/fake/cli"))
    assert "--forced-login-method" not in codex_server.command()

    async def scenario():
        with monkeypatch.context() as temp:
            temp.setattr(go_settings, "_REVIEW_SECONDS", -1)
            with pytest.raises(HTTPException):
                await authorize_codex()
        assert not sub.active()
        await authorize_codex()
        profile = sub.current_profile()
        revision = sub.read_state()["revision"]
        with sub.claim(profile):
            with pytest.raises(HTTPException):
                await action("select", "", confirm=True)
            assert sub.current_profile() == profile
            await action("revoke", sub.CODEX, confirm=True)
            assert sub.selected() == sub.PAUSED
            with pytest.raises(sub.SubscriptionBlocked):
                profile.check({})
        assert not sub.busy()
        with pytest.raises(HTTPException):
            await model_settings({"action": "subscription_select", "source": "",
                                  "revision": revision, "confirm": True})
        with pytest.raises(HTTPException):
            await action("inspect", sub.CODEX, allow_read=True, base_url="https://invalid.invalid")
        assert sub.selected() == sub.PAUSED
        await authorize_codex()
        assert sub.current_profile() != profile
        provider = create_provider(str(host.parent / "site"))
        state = sub.read_state()
        state["grants"][sub.CODEX]["profile"]["expires"] = time.time() - 1
        sub.write_state(state)
        with pytest.raises(sub.SubscriptionBlocked):
            await provider.chat([ChatMessage("user", "blocked")])
        assert all(method != "turn/start" for method, _ in cli.calls)
        (sub.directory() / "profile.json").write_text("not valid")
        with pytest.raises(sub.SubscriptionBlocked):
            sub.require_normal()
    asyncio.run(scenario())


def test_codex_only_passes_inline_images_to_the_reviewed_vision_model(host, cli):
    url = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="

    async def scenario():
        await authorize_codex()
        provider = create_provider(str(host.parent / "site"))
        for ref in ("https://invalid.invalid/shot", "file:///tmp/probe.png", "data:image/jpeg;base64,!!!"):
            with pytest.raises(sub.SubscriptionBlocked):
                await provider.chat([ChatMessage("user", "inspect", images=[{"data_url": ref}])])
        with pytest.raises(sub.SubscriptionBlocked):
            await provider.chat([ChatMessage("user", "inspect", requires_computer_image=True)])
        assert all(m != "turn/start" for m, _ in cli.calls)
        msgs = [ChatMessage("user", "inspect", requires_computer_image=True, images=[
            {"source": "computer_observation", "data_url": url, "detail": "high"}])]
        for text in ("first", "second"):
            cli.emit("item/completed", item={"id": "i", "type": "agentMessage", "text": text})
            cli.emit("turn/completed", turn={"id": "r", "status": "completed"})
            assert (await provider.chat(msgs)).content == text
            msgs.extend([ChatMessage("assistant", text), ChatMessage("user", "next")])
        inputs = [params["input"] for m, params in cli.calls if m == "turn/start"]
        assert inputs[0][-1] == {"type": "image", "url": url, "detail": "high"}
        assert len(inputs[1]) == 1 and inputs[1][0]["text"] == "next"
        history = next(params["items"] for m, params in cli.calls if m == "thread/inject_items")
        assert history[0]["content"][-1] == {"type": "input_image", "image_url": url, "detail": "high"}
    asyncio.run(scenario())


def test_local_detection_needs_consent_and_never_forwards_keys(host, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-env-must-not-reach-local-service")
    monkeypatch.setenv("OPENAI_ORG_ID", "test-org-must-not-reach-local-service")
    posts = []
    digest = ["fixture"]

    async def handle(_, request):
        assert request.url.host == "127.0.0.1" and request.url.port == 11434
        assert not any(key in request.headers for key in ("authorization", "openai-organization", "openai-project"))
        if request.method == "GET":
            assert request.url.path == "/api/ps"
            return httpx.Response(200, json={"models": [{"name": "fixture", "digest": digest[0], "size": 1},
                {"name": "hidden", "remote_host": "example.com", "digest": "a", "size": 1}]})
        if request.url.path == "/api/show":
            assert json.loads(request.content) == {"model": "fixture"}
            return httpx.Response(200, json={"capabilities": ["completion", "tools", "vision"]})
        posts.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "local", "model": "fixture", "object": "chat.completion",
            "created": 1, "choices": [{"index": 0, "message": {"role": "assistant", "content": "hello"},
                                       "finish_reason": "stop"}]})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)

    async def scenario():
        review = (await action("inspect", "local-ollama", allow_read=True))["review"]
        assert review["models"]["chat"] == ["fixture"] and not sub.active()
        assert review["tools"] == review["vision"] == ["fixture"]
        await action("authorize", "local-ollama", ticket=review["ticket"], model="fixture", allow_inference=True)
        agent = create_provider(str(host.parent / "site"))
        worker = clone_provider(agent)
        assert (await worker.chat([ChatMessage("user", "hi")])).content == "hello"
        digest[0] = "switched"
        with pytest.raises(sub.SubscriptionBlocked):
            await agent.chat([ChatMessage("user", "stop")])
        assert len(posts) == 1
        await worker.close()
        await agent.close()
    asyncio.run(scenario())


def test_client_grant_owns_a_model_step_and_keeps_tool_execution_on_host(host, monkeypatch):
    """An offline peer over real stdin/stdout. No CLI installation or accounts."""
    from tcode_agent.providers import client_process
    directory = host / "bin"
    directory.mkdir()
    command = directory / ("kiro-cli.exe" if os.name == "nt" else "kiro-cli")
    command.write_text(r'''
import json, os, sys
from pathlib import Path
assert sys.argv[1:] == ["acp"] and "OPENAI_API_KEY" not in os.environ
assert Path.cwd().name.startswith("bt-client-")
log = Path(__file__).with_name("prompts")
for line in sys.stdin:
    request = json.loads(line)
    method, data = request["method"], request["params"]
    if method == "initialize":
        assert not data["clientCapabilities"]["terminal"]
        result = {"protocolVersion": 2, "info": {"name": "test"}}
    elif method == "session/new":
        assert data["mcpServers"] == []
        result = {"sessionId": "s", "configOptions": [{"configId": "model", "currentValue": "auto",
            "options": [{"value": x} for x in ("auto", "fast", "demo")]}]}
    elif method == "session/set_config_option":
        assert data["value"] == "demo" and data["type"] == "id"
        result = {"configOptions": [{"configId": "model", "currentValue": "demo"}]}
    elif method == "session/prompt":
        text = data["prompt"][0]["text"]
        call = {"name": "host_read", "arguments": {"sample": 3 if "bad type" in text else "label"}}
        reply = {"answer": "checked"} if "returned evidence" in text else {
            "calls": [call], "commentary": {"summary": "I’ll verify the label against the source."}}
        with log.open("a") as out:
            out.write("step\n")
        for update in ({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": json.dumps(reply)}},
                       {"sessionUpdate": "state_update", "state": "idle", "stopReason": "end_turn"}):
            print(json.dumps({"jsonrpc": "2.0", "method": "session/update",
                              "params": {"sessionId": "s", "update": update}}), flush=True)
        result = {}
    else:
        raise ValueError(method)
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
''')
    command.chmod(0o700)
    monkeypatch.setenv("OPENAI_API_KEY", "not-forwarded")
    monkeypatch.setenv("TCODE_CLIENT_BIN_DIR", str(directory))
    monkeypatch.setattr(client_process, "_program", lambda path: (sys.executable, "-I", str(path)))
    log = directory / "prompts"

    async def scenario():
        listing = (await model_settings({"action": "list"}))["subscriptions"]
        item = next(c for c in listing["clients"] if c["id"] == "kiro")
        assert item["mode"] == "client" and item["detected"]
        assert not sub.directory().exists()
        with pytest.raises(HTTPException):
            await action("inspect", "kiro", allow_read=True, launch_id=item["launch_id"])
        info = (await action("inspect", "kiro", allow_read=True, allow_launch=True,
                             launch_id=item["launch_id"]))["review"]
        assert info["models"]["chat"] == ["demo"] and not info["meters"]
        assert not sub.active()
        await action("authorize", "kiro", ticket=info["ticket"], model="demo",
                     included_only=True, allow_inference=True)
        assert not log.exists()
        worker = clone_provider(create_provider(str(host.parent / "site")))
        assert worker.model_ref == "client-kiro/demo"
        schema = {"type": "object", "properties": {"sample": {"type": "string"}}, "required": ["sample"]}
        tools = [ToolDefinition("host_read", "read", schema)]
        with pytest.raises(sub.SubscriptionBlocked):
            await worker.chat([ChatMessage("user", "bad type")], tools)
        messages = [ChatMessage("user", "read a label")]
        answer = await worker.chat(messages, tools)
        assert answer.tool_calls[0]["function"]["name"] == "host_read"
        assert not answer.content and answer.action_commentary == "I’ll verify the label against the source."
        messages.extend([ChatMessage("assistant", "", tool_calls=answer.tool_calls),
                         ChatMessage("tool", "returned evidence", tool_call_id=answer.tool_calls[0]["id"])])
        result = await worker.chat(messages, tools)
        assert result.content == "checked" and result.reported_model is None
        command.write_text("installation changed")
        with pytest.raises(sub.SubscriptionBlocked):
            await worker.chat(messages, tools)
        await action("revoke", "kiro", confirm=True)
        assert sub.selected() == sub.PAUSED and log.read_text().splitlines() == ["step"] * 3
    asyncio.run(scenario())


def test_only_active_client_mode_is_checked_and_approval_cannot_be_bypassed():
    from tcode_agent.providers.client_acp import _check_status, Blocked, BillingUnverified
    from tcode_agent.providers.client_subscription import _info

    _check_status({"modes": {"currentModeId": "default", "availableModes": [{"id": "yolo"}]},
                   "configOptions": [{"id": "fast_mode", "currentValue": False}]})
    for unsafe in ({"modes": {"currentModeId": "yolo"}}, {"currentModeId": "bypassPermissions"},
                   {"configOptions": [{"configId": "auto_approve", "currentValue": True}]}):
        with pytest.raises(Blocked, match="批准"):
            _check_status(unsafe)
    with pytest.raises(BillingUnverified):
        _check_status({"configOptions": [{"configId": "use_balance", "currentValue": "on"}]})
    with pytest.raises(Blocked, match="账号不一致"):
        _info(None, ("one@example.invalid", "", ""), ("two@example.invalid", "", ""), {}, None)
