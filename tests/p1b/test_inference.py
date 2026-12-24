"""P2. Real site gate, device exchange, authority and receipts. No external requests."""
import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import httpx
import pytest

from test_devices import Device
from tcode_agent.protocol.inference import ROOT, canonical, decode, digest
from tcode_agent.server import auth, inference_catalog as catalog
from tcode_agent.providers.base import ChatResponse

REF = "private/qwen"
URL = "http://127.0.0.1:8288/v1"
MARKER = "private-body-canary"


class Model:
    def __init__(self, lab, monkeypatch):
        self.lab = lab
        self.owner = lab.owner()
        self.d = Device(lab, self.owner).connect()
        self.root = lab.home / "operator"
        self.root.mkdir()
        monkeypatch.setenv("TCODE_CONFIG_ROOT", str(self.root))
        self.spec = {"npm": "@ai-sdk/openai-compatible", "options": {"baseURL": URL, "apiKey": "test-only-secret"},
                     "models": {"qwen": {"name": "Qwen"}}}
        self.rule = {"recipient": "实验室", "members": {self.owner.tid: [self.owner.uid]},
                     "revision": "one", "dedicated_url": URL, "tools": True}
        self.write()
        self.calls = []
        self.events = [{"delta": {"content": "你"}}, {"delta": {"content": "好"}, "finish_reason": "stop"}]
        self.code = 200
        self.done = True

        def handle(req):
            self.calls.append(req)
            lines = [canonical({"choices": [choice]}) for choice in self.events]
            lines.append(b'{"choices":[],"usage":{"total_tokens":42,"extra":1}}')
            if self.done:
                lines.append(b"[DONE]")
            return httpx.Response(self.code, headers={"Content-Type": "text/event-stream"},
                                  content=b"".join(b"data: " + row + b"\n\n" for row in lines))
        monkeypatch.setattr(catalog.Target, "client", lambda _: httpx.AsyncClient(transport=httpx.MockTransport(handle)))

    def write(self):
        (self.root / "tcode.json").write_bytes(canonical(dict(provider={"private": self.spec},
                                                            site_inference={REF: self.rule})))

    def call(self, path, data=None, *, device=None, ticket=None, status=200):
        d = device or self.d
        headers = d.auth.copy()
        if ticket:
            headers["x-tcode-inference"] = ticket
        resp = d.client.request("POST" if data is not None else "GET", ROOT + path, json=data, headers=headers)
        assert resp.status_code == status, resp.text[:200]
        if status >= 400:
            error = resp.json()
            assert set(error) == {"reason_code", "retryable", "next_action"}
            assert error["retryable"] is False and MARKER not in resp.text
            assert URL not in resp.text and "secret" not in resp.text
        if resp.headers.get("content-type", "").startswith("application/x-ndjson"):
            rows = [json.loads(x) for x in resp.content.splitlines()]
            assert [x["seq"] for x in rows] == list(range(1, len(rows)+1))
            assert all(x["inference_id"] == data["inference_id"] for x in rows)
            return rows
        return resp.json()

    def body(self):
        model, = self.call("/models")["models"]
        return dict(profile="jcs-v1", inference_id=uuid4().hex, model=REF, version=model["version"],
                    purpose="chat", tools=[], messages=[{"role": "user", "content": MARKER}], max_tokens=400)

    def authorize(self, data, status=200):
        intent = {k: data[k] for k in ("profile", "inference_id", "model", "version", "purpose")}
        return self.call("/authorize", intent | {"digest": digest(data)}, status=status)

    def submit(self, data, **kw):
        return self.call("/requests", data, ticket=self.authorize(data)["permit"], **kw)


@pytest.fixture
def model(lab, monkeypatch):
    return Model(lab, monkeypatch)


def test_site_chat_uses_provider_routing_headers_only_for_opencode(model):
    model.rule.pop("dedicated_url")
    for base, official in [("https://opencode.ai/inference/go/openai/v1", True),
                           ("https://models.example.test/inference/go/openai/v1", False)]:
        model.spec["options"]["baseURL"] = base
        model.write()
        assert model.submit(model.body())[-1]["type"] == "end"
        request = model.calls[-1]
        assert str(request.url) == base + "/chat/completions"
        if official:
            session = request.headers["x-opencode-session"]
            assert session.startswith("tcode-") and len(session) == 70 and MARKER not in session
        else:
            assert "x-opencode-session" not in request.headers


def test_only_deployment_can_pin_a_tunnel_endpoint(model):
    model.rule.pop("dedicated_url")
    url = "https://provider.example.test/v1"
    model.spec["options"]["baseURL"] = url
    model.write()
    prior = model.body()
    model.rule["tunnel_url"] = url
    model.write()
    model.authorize(prior, status=409)
    assert model.submit(model.body())[-1]["type"] == "end"
    for value in ["https://other.example.test/v1", url + "/v2", True]:
        model.rule["tunnel_url"] = value
        model.write()
        model.call("/models", status=503)
    for base in ["https://provider.example.test:8000/v1", "https://198.18.0.7/v1", "https://8.8.8.8/v1"]:
        model.spec["options"]["baseURL"] = model.rule["tunnel_url"] = base
        model.write()
        model.call("/models", status=503)
    model.spec["options"]["baseURL"] = model.rule["tunnel_url"] = url
    model.spec["options"]["webModelService"] = "editor-service"
    model.write()
    model.call("/models", status=503)


def test_tunnel_keeps_tls_hosts_and_checks_all_answers(monkeypatch):
    from tcode_agent.providers.web_model_transport import guarded_client

    async def check():
        endpoint = "https://provider.example.test/v1/chat/completions"
        addresses = ["198.18.0.7"]

        async def resolve(*args, **kwargs):
            return [(0, 0, 0, "", (address, 443)) for address in addresses]

        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
        async with guarded_client(allow_loopback=False) as regular:
            with pytest.raises(httpx.ConnectError):
                await regular._transport._pin(httpx.Request("POST", endpoint))
        async with guarded_client(allow_loopback=False, tunnel_endpoint=endpoint) as client:
            pin = client._transport._pin
            actual = await pin(httpx.Request("POST", endpoint))
            assert actual.url.host == addresses[0]
            assert actual.headers["Host"] == actual.extensions["sni_hostname"] == "provider.example.test"
            for url in [endpoint.replace("provider", "other"), endpoint + "/other"]:
                with pytest.raises(httpx.ConnectError):
                    await pin(httpx.Request("POST", url))
            for rejected in ["127.0.0.1", "169.254.169.254", "10.5.1.2", "::1"]:
                addresses[:] = ["198.18.0.7", rejected]
                with pytest.raises(httpx.ConnectError):
                    await pin(httpx.Request("POST", endpoint))
    asyncio.run(check())


def test_unreachable_provider_returns_a_specific_non_replayed_receipt(model, monkeypatch):
    def offline(_):
        raise httpx.ConnectError("unavailable private endpoint")

    monkeypatch.setattr(catalog.Target, "client", lambda _: httpx.AsyncClient(transport=httpx.MockTransport(offline)))
    body = model.body()
    response = model.submit(body)
    assert response[-1]["reason_code"] == "upstream_unavailable"
    receipt = model.call("/requests/" + body["inference_id"])
    assert receipt["status"] == "failed" and not receipt["retryable"]
    assert "private endpoint" not in str(response)


def test_real_gate_stream_receipt_and_replay(model):
    m = model
    meta = m.call("/models")
    assert all(v not in str(meta) for v in [URL, "apiKey", "test-only-secret", "members"])
    assert m.owner.client.get(ROOT + "/models", headers=m.owner.headers).status_code == 403
    data = m.body()
    other = Device(m.lab, m.owner).connect()
    ticket = m.authorize(data)["permit"]
    m.call("/requests", data, status=403)
    m.call("/requests", data, ticket=ticket, device=other, status=403)
    m.call("/requests", data | {"max_tokens": 42}, ticket=ticket, status=403)
    assert not m.calls
    result = m.call("/requests", data, ticket=ticket)
    assert [r["type"] for r in result] == ["accepted", "text", "text", "end"], result
    assert result[-1]["usage"] == {"total_tokens": 42}
    m.call("/requests", data, ticket=ticket, status=403)
    path = "/requests/" + data["inference_id"]
    receipt = m.call(path)
    assert receipt["status"] == "completed"
    assert m.authorize(data) == {"receipt": receipt}
    assert m.authorize(data | {"max_tokens": 300}, status=409)["reason_code"] == "idempotency_conflict"
    m.call(path, device=other, status=404)
    assert m.call(path + "/cancel", {}) == receipt
    req, = m.calls
    assert str(req.url) == URL + "/chat/completions"
    assert req.headers["authorization"] == "Bearer test-only-secret"
    assert json.loads(req.content)["messages"] == data["messages"]
    with auth._connect() as db:
        assert MARKER not in "\n".join(db.iterdump())


def test_policy_revocation_and_version_checked_before_any_body(model):
    m = model
    data = m.body()
    ticket = m.authorize(data)["permit"]
    m.rule["revision"] = "two"
    m.write()
    m.call("/requests", data, ticket=ticket, status=409)
    m.authorize(data, status=409)
    data = m.body()
    ticket = m.authorize(data)["permit"]
    m.rule["members"] = {}
    m.write()
    assert not m.call("/models")["models"]
    m.call("/requests", data, ticket=ticket, status=403)
    m.authorize(data, status=403)
    assert not m.calls


def test_no_payload_overrides_or_auxiliary_or_implicit_target(model):
    m = model
    data = m.body()
    for key in ["url", "api_key", "tool_approval", "workdir", "session_id"]:
        m.submit(data | {key: "invalid"}, status=400)
    m.authorize(data | {"purpose": "summarize"}, status=400)
    m.spec["options"]["baseURL"] = "http://169.254.169.254:8288/v1"
    m.rule["dedicated_url"] = m.spec["options"]["baseURL"]
    m.write()
    m.call("/models", status=503)
    assert not m.calls


def test_no_execute_partial_invalid_or_limited(model):
    m = model
    def body():
        return m.body() | {"tools": [{"name": "write", "description": "create", "parameters": {}}]}
    m.events = [{"delta": {"tool_calls": [{"index": 0, "id": "suggestion", "function":
                {"name": "write", "arguments": '{"path":'}}]}},
                {"delta": {"tool_calls": [{"index": 0, "function": {"arguments": '"tmp"}'}}]},
                 "finish_reason": "tool_calls"}]
    m.done = False
    result = m.submit(body())
    assert [r["type"] for r in result] == ["accepted", "error"]
    m.done = True
    result = m.submit(body())
    assert [r["type"] for r in result] == ["accepted", "suggestions", "end"]
    assert result[1]["calls"][0]["function"]["arguments"] == '{"path":"tmp"}'
    m.events[0]["delta"]["tool_calls"][0]["function"]["name"] = "shell"
    assert m.submit(body())[-1]["type"] == "error"
    m.code = 429
    assert m.submit(body())[-1]["reason_code"] == "rate_limited"
    assert len(m.calls) == 4


def test_cancel_while_upstream_silent(model, monkeypatch):
    m = model
    started, stopped = threading.Event(), threading.Event()

    async def stalled(*args):
        started.set()
        try:
            await asyncio.sleep(20)
            yield ChatResponse("late")
        finally:
            stopped.set()

    monkeypatch.setattr("tcode_agent.server.inference_api._upstream", stalled)
    data = m.body()
    path = "/requests/" + data["inference_id"]
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(m.submit, data)
        assert started.wait(3)
        assert m.call(path)["status"] == "running"
        assert m.call(path + "/cancel", {})["status"] == "cancelled"
        assert stopped.wait(2)
        assert future.result(timeout=3)[-1]["reason_code"] == "cancelled"
    assert m.authorize(data)["receipt"]["status"] == "cancelled"


def test_concurrent_same_number_renews_permit_without_second_dispatch(model):
    m = model
    data = m.body()
    first, second = (m.authorize(data)["permit"] for _ in range(2))
    assert first != second
    barrier = threading.Barrier(2)

    def send(ticket):
        barrier.wait(3)
        return m.call("/requests", data, ticket=ticket)

    with ThreadPoolExecutor(2) as pool:
        responses = list(pool.map(send, (first, second)))
    trace, = [r for r in responses if isinstance(r, list)]
    prior, = [r["receipt"] for r in responses if isinstance(r, dict)]
    assert prior["inference_id"] == data["inference_id"] and prior["status"] in {"running", "completed"}
    assert trace[-1]["type"] == "end" and len(m.calls) == 1
    assert m.authorize(data)["receipt"]["status"] == "completed"


def test_expired_permit_not_valid_and_unknown_epoch_never_replays(model):
    from tcode_agent.server import site_identity
    m = model
    data = m.body()
    permit = m.authorize(data)["permit"]
    with site_identity.transaction() as db:
        db.execute("UPDATE site_ephemeral SET expires=0 WHERE purpose LIKE 'infer:%'")
    assert m.call("/requests", data, ticket=permit, status=403)["next_action"] == "stop"
    assert not m.calls
    m.submit(data)
    with site_identity.transaction() as db:
        db.execute("UPDATE site_inference_calls SET status='running',run='stale' WHERE id=?", (data["inference_id"],))
    old = m.authorize(data)["receipt"]
    assert old["status"] == "unknown" and not old["retryable"]
    assert m.call("/requests/" + data["inference_id"] + "/cancel", {}) == old
    assert len(m.calls) == 1


def test_jcs_vectors_and_rejected_json():
    for value, expected in [
        ({"b": 2, "files": [], "a": "示例"}, "cb53b1f0b9c760c825e90abe7faa0bde0b2556492989a89831a763e515c89bdc"),
        ({"b": 2, "files": ["x", "y"], "a": "示例"}, "e1fcd7cb2b2a479cdd9ca474e797a6b865e7d1f5f351f4599123057137030836"),
        ({"b": 2, "files": ["y", "x"], "a": "示例"}, "cad04154a3c339a51b638d8fe3c433260c52c637107c4da1122a114a0325a4fb"),
        ({"\ue000": 2, "\U00010000": 1, "x": -0.0}, "6f0459f3cd3b3c85b2614abb13cd2a4030a7e6fa1cc5cbb9b4f270bbb39dfd8b"),
    ]:
        assert digest(value) == "sha256:" + expected
    for raw in ('{"a":0,"a":1}', '{"x":NaN}', '{"x":1e400}', '{"x":9007199254740992}',
                r'{"a":"\ud800"}', b'\xff'):
        with pytest.raises(ValueError):
            decode(raw)


def test_empty_site_answer_never_publishes_success_or_retries(model):
    model.events = [{"delta": {"content": "  ", "reasoning_content": "PRIVATE-ONLY"}, "finish_reason": "stop"}]
    data = model.body()
    frames = model.submit(data)
    assert frames[-1]["type"] == "error" and "PRIVATE-ONLY" not in str(frames)
    assert model.authorize(data)["receipt"]["status"] == "interrupted"
    assert len(model.calls) == 1
