"""Go-only inference and recovery. No network or real provider credentials."""
import asyncio
from contextlib import closing
import json
import sqlite3
import time
from types import SimpleNamespace

import httpx
import pytest

from tcode_agent.config.manager import ConfigManager
from tcode_agent.providers import ChatMessage, ToolDefinition, clone_provider, create_provider
from tcode_agent.providers import go_metering as meter, go_profile as go
from tcode_agent.providers.go import GoProvider


@pytest.fixture
def subscription(station, monkeypatch):
    db = station.parent / "opencode.db"
    monkeypatch.setenv("TCODE_GO_CLI_DB", str(db))
    monkeypatch.setenv("TCODE_GO_PROFILE", str(station.parent / "go"))
    monkeypatch.setattr(meter, "_closing", False)
    credential = {
        "type": "oauth", "access": "test-only-secret", "expires": (time.time() + 3600) * 1000,
        "metadata": {"server": go.ORIGIN, "accountID": "one", "orgID": "org"},
    }

    def save():
        with closing(sqlite3.connect(db)) as con, con:
            con.execute("CREATE TABLE IF NOT EXISTS credential(id PRIMARY KEY, integration_id, active, value)")
            con.execute("INSERT OR REPLACE INTO credential VALUES('local','opencode',1,?)", (json.dumps(credential),))

    save()
    catalog = {"id": "fixture", "type": "chat", "go": {"monthly_usage": {"go": 1}},
               "recommended_api": "chat-completions", "capabilities": {"tools": {"supported": True}}}
    state = SimpleNamespace(posts=[], replies=[], percent=8, credential=credential, save=save, catalog=catalog)

    def handle(transport, request):
        assert request.headers["authorization"] == "Bearer test-only-secret"
        if request.method == "POST":
            assert str(request.url) in meter.ROUTES.values()
            state.posts.append(json.loads(request.content))
            return state.replies.pop(0)
        assert request.method == "GET"
        if str(request.url) == go.ROOT + "/v1/models":
            return httpx.Response(200, json={"data": [
                catalog, dict(catalog, id="balance", go={}), dict(catalog, id="cheap-free"),
                dict(catalog, id="no-tools", capabilities={}),
                dict(catalog, id="higher-plan", go={"monthly_usage": {"go-plus": 5}}),
                {"id": "vectors", "type": "embedding", "recommended_api": "embeddings",
                 "go": {"monthly_usage": {"go": 1}}, "limit": {"context": 32768, "output": 0}},
            ]})
        if str(request.url) == go.ORIGIN + "/console/api/v2/budget-policies":
            return httpx.Response(403)
        assert str(request.url) == go.ROOT + "/v1/usage"
        window = {"percent": state.percent, "status": "ok", "resetsAt": "2030-01-01T00:00:00Z"}
        return httpx.Response(200, json={"usage": dict.fromkeys(go.METERS, window)})

    async def async_handle(*args):
        return handle(*args)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", async_handle)
    with pytest.raises(go.GoBlocked):
        go.connect("fixture")  # No workspace-wide budget verification and no explicit confirmation.
    go.connect("fixture", embedding="vectors", balance_disabled=True)
    state.profile = go.current_profile()
    return state


def test_go_host_binding_cannot_be_overridden_or_silently_renewed(subscription, station):
    s = subscription
    profile = s.profile
    assert set(go.inspect_account()[2]["chat"]) == {"fixture"}
    for malformed in ({"modalities": {"input": "image/png"}}, {"limit": {"context": "unknown"}},
                      {"capabilities": {"tools": "yes"}}, {"go": {"monthly_usage": {"go": float("inf")}}}):
        assert not go._catalog({"data": [{**s.catalog, **malformed}]})["chat"]
    with pytest.raises(go.GoBlocked):
        meter.request_json(profile, "chat", {})
    s.catalog["go"]["unavailable_in_region"] = True
    with pytest.raises(go.GoBlocked):
        profile.preflight(kind="chat")
    del s.catalog["go"]["unavailable_in_region"]
    config = {}
    profile.apply(config)
    config["provider"][go.PROVIDER]["options"]["baseURL"] = "https://invalid.example"
    with ConfigManager.bind_snapshot("stale", config, workdir=str(station)), pytest.raises(go.GoBlocked):
        create_provider()
    s.credential["metadata"]["orgID"] = "changed"
    s.save()
    with pytest.raises(go.GoBlocked):
        profile.preflight()
    with pytest.raises(go.GoBlocked):
        go.connect("fixture", balance_disabled=True)
    s.credential["metadata"]["orgID"] = "org"
    s.save()
    path = profile.directory / "profile.json"
    path.write_text(json.dumps(dict(json.loads(path.read_text()), balance_disabled_at=time.time() - 90000)))
    with pytest.raises(go.GoBlocked):
        profile.preflight()
    assert go.active() and not s.posts
    path.unlink()
    with pytest.raises(go.GoBlocked):
        go.current_profile()
    assert go.active()


def _stream(*events, done=True):
    text = "".join("data: " + json.dumps(dict(model="fixture", **event)) + "\n\n" for event in events)
    return httpx.Response(200, text=text + ("data: [DONE]\n\n" if done else ""))


def test_go_stream_requires_receipt_before_dispatch_and_retains_tool_result(subscription, station):
    from tcode_agent.harness.model.response import decode_tool_calls
    from tcode_agent.harness.model.topic import consume_topic, with_topic_tool
    from tcode_agent.harness.prompt_builder import AgentPromptBuilder

    s = subscription
    config = {}
    s.profile.apply(config)
    usage = {"cost": 0, "total_tokens": 20, "opencode": {"billing_source": "go", "allowance": 0.001}}
    part = {"index": 0, "id": "read_1", "function": {"name": "counter", "arguments": "{"}}
    topic = {"index": 1, "id": "display", "function": {"name": "update_topic", "arguments": '{"summary":"Checking '}}
    first = {"choices": [{"delta": {"tool_calls": [part, topic]}}]}
    last = {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "}"}},
                                                  {"index": 1, "function": {"arguments": 'the counter."}'}}]},
                         "finish_reason": "tool_calls"}]}
    final = {"choices": [{"delta": {"content": "31"}, "finish_reason": "stop"}]}
    s.replies.extend([_stream(first, last, {"usage": usage}), _stream(final, {"usage": usage}),
                      _stream(first, last, {"usage": usage}, done=False)])

    async def exercise():
        with ConfigManager.bind_snapshot("authorized", config, workdir=str(station)):
            parent = create_provider(session_id="private-session")
            child = clone_provider(parent)
        messages = [ChatMessage("user", "private-instruction")]
        tools = [ToolDefinition("counter", "Read the counter", {"type": "object", "properties": {}})]
        offered = with_topic_tool(SimpleNamespace(provider=parent, messages=messages), tools)
        try:
            reply = await parent.chat(messages, offered, on_text_delta=lambda _: None)
            assert [t["function"]["name"] for t in s.posts[0]["tools"]] == ["counter", "update_topic"]
            decoded, invalid = decode_tool_calls(AgentPromptBuilder, reply, offered)
            call, = consume_topic(reply, offered, decoded, invalid)
            assert not invalid and reply.action_commentary == "Checking the counter."
            assert call["id"] == "read_1" and call["function"]["arguments"] == {}
            messages += [ChatMessage("assistant", reply.action_commentary, tool_calls=[reply.tool_calls[0]]),
                         ChatMessage("tool", "31", tool_call_id=call["id"])]
            output = await child.chat(messages, tools, on_text_delta=lambda _: None)
            assert output.content == "31" and s.posts[1]["messages"][-1]["tool_call_id"] == call["id"]
            assert "update_topic" not in str(s.posts[1]["messages"])
            with pytest.raises(go.GoBlocked):
                async for chunk in child.chat_stream(messages, offered):
                    assert not chunk.tool_calls
            with pytest.raises(go.GoBlocked):
                await parent.chat(messages, tools)
        finally:
            await parent.close()
            await child.close()

    asyncio.run(exercise())
    result = meter.audit(s.profile)
    assert len(s.posts) == 3 and result["verified"] == 2 and result["unverified"] == 1
    assert result["reported_charge"] == 0 and result["pending"]
    assert result["models"] == [dict(model="fixture", kind="chat", verified=2, allowance=0.002, tokens=40)]
    request_id = result["pending"][0]["id"]
    with pytest.raises(go.GoBlocked):
        meter.quarantine(s.profile, request_id)
    meter.quarantine(s.profile, request_id, interrupted_stream=True)
    result = meter.audit(s.profile)
    assert result["retired"] == result["unverified"] == 1 and not result["pending"]
    with pytest.raises(go.GoBlocked), meter.new_attempt(s.profile, "chat", "private-session", "", {}):
        pytest.fail("A quarantined session must never send again")
    for name in ("usage.sqlite3", "profile.json"):
        raw = (s.profile.directory / name).read_bytes()
        assert not any(x in raw for x in (b"private-session", b"private-instruction", b"test-only-secret"))


def test_go_desktop_interrupted_stream_review_new_session_and_exit(subscription, station, monkeypatch):
    from fastapi import HTTPException
    from tcode_agent.providers import subscriptions
    from tcode_agent.server.desktop_models import model_settings

    s = subscription
    monkeypatch.delenv("TCODE_GO_PROFILE")
    monkeypatch.setenv("TCODE_DESKTOP_MANAGED", "1")
    monkeypatch.setenv("TCODE_CONFIG_ROOT", str(station.parent / "desktop"))
    messages = [ChatMessage("user", "private")]
    first = {"choices": [{"delta": {"content": "partial"}}]}
    final = {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}
    usage = {"cost": 0, "opencode": {"billing_source": "go", "allowance": 0.001}}
    s.replies.extend([_stream(first, done=False), _stream(final, {"usage": usage})])

    async def exercise():
        revision = ""

        async def settings(action, source=subscriptions.GO, **fields):
            nonlocal revision
            response = await model_settings(dict(action=action, source=source, revision=revision, **fields))
            if "subscriptions" in response:
                revision = response["subscriptions"]["revision"]
            return response

        inspected = await settings("subscription_inspect", allow_read=True)
        await settings("subscription_authorize", allow_inference=True, ticket=inspected["review"]["ticket"],
                       model="fixture", balance_disabled=True)
        profile = go.current_profile()
        original = GoProvider(profile, session_id="original")
        fresh = GoProvider(profile, session_id="fresh")
        try:
            stream = original.chat_stream(messages)
            assert (await anext(stream)).content == "partial"
            with pytest.raises(HTTPException):
                await settings("subscription_select", source="", confirm=True)
            await stream.aclose()
            with pytest.raises(go.GoBlocked):
                await fresh.chat(messages)
            exit_mode = dict(action="subscription_select", source="", confirm=True)
            with pytest.raises(HTTPException):
                await settings("subscription_select", source="", confirm=False)
            refreshed = await settings("subscription_refresh")
            item, = refreshed["subscriptions"]["grants"][subscriptions.GO]["audit"]["pending"]
            assert item["recovery"] == "stream" and item["http_status"] == 200
            review = dict(action="subscription_go_retire", request_id=item["id"],
                          reviewed_usage=True, interrupted_stream=True)
            for invalid in (dict(reviewed_usage=False), dict(interrupted_stream=False),
                            dict(request_id="0" * 32), dict(extra=True)):
                with pytest.raises(HTTPException) as denied:
                    await settings(**(review | invalid))
                assert denied.value.status_code == 409
            assert len(s.posts) == 1 and meter.audit(profile)["pending"]
            await settings(**review)
            assert go.active() and meter.audit(profile)["retired"] == 1
            with pytest.raises(go.GoBlocked):
                await original.chat(messages)
            assert (await fresh.chat(messages, on_text_delta=lambda _: None)).content == "ok"
            await settings(**exit_mode)
            assert not subscriptions.active() and len(s.posts) == 2
            result = meter.audit(profile)
            assert result["verified"] == result["unverified"] == result["retired"] == 1
            assert not result["pending"]
            # A complete 200 without usage is not a disconnected stream.
            await settings("subscription_select", confirm=True)
            disputed = GoProvider(go.current_profile(), session_id="disputed")
            try:
                s.replies.append(_stream(final))
                with pytest.raises(go.GoBlocked):
                    await disputed.chat(messages, on_text_delta=lambda _: None)
                item, = meter.audit(profile)["pending"]
                assert item["recovery"] is None
                with pytest.raises(HTTPException):
                    await settings(**(review | {"request_id": item["id"]}))
                await settings(**exit_mode)
                assert not subscriptions.active() and meter.audit(profile)["pending"] == [item]
                await settings("subscription_select", confirm=True)
                with pytest.raises(go.GoBlocked), meter.new_attempt(go.current_profile(), "chat", "again", "", {}):
                    pytest.fail("Reconnecting must not clear the unresolved receipt")
                await settings(**exit_mode)
                assert len(s.posts) == 3
            finally:
                await disputed.close()
        finally:
            await original.close()
            await fresh.close()

    asyncio.run(exercise())


def test_go_disconnect_keeps_partial_charge_blocked(subscription):
    s = subscription

    async def exercise():
        disputed = GoProvider(s.profile, session_id="disputed")
        try:
            messages = [ChatMessage("user", "private")]
            first = {"choices": [{"delta": {"content": "partial"}}]}
            bill = {"cost": 0.07, "opencode": {"billing_source": "balance"}}
            s.replies.append(_stream(first, {"usage": bill}, done=False))
            with pytest.raises(go.GoBlocked):
                await disputed.chat(messages, on_text_delta=lambda _: None)
            status = meter.audit(s.profile)
            item, = status["pending"]
            assert item["recovery"] is None and status["reported_charge"] == 0.07
            with pytest.raises(go.GoBlocked):
                meter.quarantine(s.profile, item["id"], interrupted_stream=True)
        finally:
            await disputed.close()

    asyncio.run(exercise())


def test_go_shared_quota_cooldown_and_non_subscription_charge_stop_all_calls(subscription):
    s = subscription
    messages = [ChatMessage("user", "read")]

    async def exercise():
        provider = GoProvider(s.profile)
        try:
            s.percent = 100
            with pytest.raises(go.GoRateLimited):
                await provider.chat(messages)
            assert not s.posts
            s.percent = 5
            s.replies.append(httpx.Response(429, headers={"Retry-After": "120"}))
            with pytest.raises(go.GoRateLimited):
                await provider.chat(messages)
            with pytest.raises(go.GoRateLimited):
                meter.request_json(s.profile, "embedding", {"input": ["one"]})
            assert len(s.posts) == 1 and meter.audit(s.profile)["resume_at"] > time.time() + 100
            with meter.ledger(s.profile) as db:
                db.execute("UPDATE go_pauses SET resume_at=0")
            usage = {"cost": 0.03, "opencode": {"billing_source": "balance", "allowance": 0}}
            s.replies.append(httpx.Response(200, json={"model": "vectors", "usage": usage}))
            with pytest.raises(go.GoBlocked):
                meter.request_json(s.profile, "embedding", {"input": ["two"]})
            with pytest.raises(go.GoBlocked):
                await provider.chat(messages)
        finally:
            await provider.close()

    asyncio.run(exercise())
    result = meter.audit(s.profile)
    assert len(s.posts) == 2 and result["wrong_source"] == 1 and result["rejected"] == 1
    with pytest.raises(go.GoBlocked):
        meter.quarantine(s.profile, result["pending"][0]["id"], interrupted_stream=True)


def _check_decision_admission(subscription, monkeypatch):
    from tcode_agent.runtime.verification import verification_chat

    async def exercise():
        s = subscription
        provider = GoProvider(s.profile)
        send = provider._http.post
        verified = meter.audit(s.profile)["verified"]
        options = dict(source="workflow_discovery", messages=[ChatMessage("user", "check")])

        async def delayed(*args, **kwargs):
            await asyncio.sleep(.03)
            return await send(*args, **kwargs)

        monkeypatch.setattr(provider._http, "post", delayed)
        s.replies.append(httpx.Response(200, json={
            "model": "fixture", "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"cost": 0, "total_tokens": 4, "opencode": {"billing_source": "go", "allowance": .001}},
        }))
        try:
            checked = await s.profile.preflight_async(provider._http)

            async def ready(*args, **kwargs):
                return checked

            async def pending(*args, **kwargs):
                await asyncio.Event().wait()

            monkeypatch.setattr(type(s.profile), "preflight_async", pending)
            for model in (provider, SimpleNamespace(chat=pending)):
                with pytest.raises(TimeoutError):
                    await verification_chat(model, decision_timeout=.01, **options)
            assert not s.posts and not meter.audit(s.profile)["pending"]
            monkeypatch.setattr(type(s.profile), "preflight_async", ready)
            reply = await verification_chat(provider, decision_timeout=.01, **options)
            assert reply.content == "ok" and len(s.posts) == 1
            assert "admission_timeout" not in s.posts[0] and meter.audit(s.profile)["verified"] == verified + 1
        finally:
            await provider.close()

    asyncio.run(exercise())


def test_go_desktop_shutdown_rejects_late_work_and_settles_admitted_calls(subscription, monkeypatch):
    s = subscription

    async def exercise():
        with meter.new_attempt(s.profile, "chat", "active", "", {}) as request:
            request.start(200)
            waiter = asyncio.create_task(meter.drain())
            await asyncio.sleep(0)
            assert not waiter.done()
            with pytest.raises(go.GoBlocked):
                meter.request_json(s.profile, "embedding", {"input": ["late index"]})
            with pytest.raises(go.GoBlocked), meter.new_attempt(s.profile, "chat", "preflight", "", {}):
                pytest.fail("An earlier preflight may not submit a new request during shutdown")
            request.verify({"cost": 0, "opencode": {"billing_source": "go", "allowance": 0.001}}, "fixture")
        assert await waiter
        assert not s.posts and meter.audit(s.profile)["verified"] == 1
        meter.start_admission()
        s.profile.preflight()

    asyncio.run(exercise())
    _check_decision_admission(subscription, monkeypatch)


def test_go_embedding_batch_keeps_order_and_rechecks_consent(subscription):
    from tcode_agent.memory.embedding_provider import EmbeddingProvider
    s = subscription
    cfg = {"model": s.profile.embedding, "options": {"goRevision": s.profile.revision}}
    reply = {"model": "vectors", "data": [{"index": 1, "embedding": [0.1, 0.6]},
                                        {"index": 0, "embedding": [0.7, 0.3]}],
             "usage": {"cost": 0, "total_tokens": 5, "opencode": {"billing_source": "go", "allowance": 0.001}}}
    s.replies.append(httpx.Response(200, json=reply))
    a, b, copy = EmbeddingProvider._embed_go(["one", "two", "one"], cfg)
    assert a == copy == [0.7, 0.3] and a is not copy and b == [0.1, 0.6]
    assert len(s.posts) == 1 and s.posts[0]["input"] == ["one", "two"]
    assert meter.audit(s.profile)["models"] == [
        dict(model="vectors", kind="embedding", verified=1, allowance=0.001, tokens=5)]
    cfg["options"]["goRevision"] = "other"
    with pytest.raises(go.GoBlocked):
        EmbeddingProvider._embed_go(["one"], cfg)
    assert len(s.posts) == 1
