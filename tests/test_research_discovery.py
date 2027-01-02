"""D10/E10 real HTTP on loopback only. Every project and recipient is isolated."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from test_research_runtime import counted as counted, enable_lab, evidence, lab_account as lab_account, ok
from tcode_agent.research import discovery, discovery_sources as sources
from tcode_agent.research.decision_store import DecisionStore

DAY = discovery.DAY


def prepare(s, field="drift", value="increase", **opts):
    s.ds = DecisionStore(research_id=s.project, **s.opts)
    q = ok(
        s.api.post(
            s.url + "/questions",
            json=dict(
                operation_id="newQ",
                text="Sensor drift at calibration? NEVER_EXPORT",
                purpose="check original",
                revisit_when=dict(type="manual"),
            ),
        )
    )["question"]["question_id"]
    s.q = q
    s.path = s.url + "/discoveries"
    s.start = time.time()
    s.anchor = evidence(s, q, "original", field=field, value=value, intent="save", **opts)
    return s


def sub(s, rev=0, enabled=True, code=200, **opt):
    body = dict(
        operation_id=f"subscribe-{rev}",
        expected_revision=rev,
        question_revision=1,
        enabled=enabled,
        question_id=s.q,
        days=1,
        confirm=True,
    )
    result = s.api.patch(s.path + "/subscription", json={**body, **opt})
    assert result.status_code == code, result.text
    return result.json()


def view(s):
    return ok(s.api.get(s.path, params={"question_id": s.q}))


def inspect(s, seq=0):
    return ok(
        s.api.post(
            s.path + "/check", json=dict(question_id=s.q, operation_id=f"local-{seq}", expected_revision=1)
        )
    )


def act(s, key, action, code=200, **opt):
    res = s.api.post(
        s.path + "/actions",
        json=dict(
            finding_id=key,
            action=action,
            operation_id=opt.pop("operation_id", action),
            expected_revision=1,
            **opt,
        ),
    )
    assert res.status_code == code, res.text
    return res.json()


def poll(s, day=0):
    return discovery.sweep(s.ds, s.start + day * DAY)


ATOM = b"""<feed xmlns="http://www.w3.org/2005/Atom">
  <entry><id>https://arxiv.org/abs/2512.12345v2</id><title>Sensor calibration</title>
  <summary>Sensor drift decreased in a paired control.</summary></entry>
  <entry><id>https://attacker.invalid/secret</id><title>Forbidden</title></entry>
  <entry><id>https://arxiv.org/abs/2512.12346</id><title>Unrelated</title>
  <summary>Sensor speed increased without a control.</summary></entry>
  <entry><id>https://arxiv.org/abs/2512.12347</id><title>Other</title>
  <summary>Sensor drift decreased. No control.</summary></entry>
</feed>"""


@pytest.fixture
def channel(counted, monkeypatch):
    s = prepare(counted)
    s.feed_hits = []
    s.entries = ATOM
    s.code = 200
    s.ready = threading.Event()
    s.done = threading.Event()
    s.done.set()

    class Target(BaseHTTPRequestHandler):
        def do_GET(self):
            s.feed_hits.append((self.path, dict(self.headers), s.account.view()))
            s.ready.set()
            s.done.wait(5)
            self.send_response(s.code)
            self.send_header("Content-Type", "application/atom+xml")
            if s.code == 302:
                self.send_header("Location", "http://127.0.0.1:1/not-allowed")
            self.end_headers()
            self.wfile.write(s.entries)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Target) as receiver:
        thread = threading.Thread(target=lambda: receiver.serve_forever(0.05), daemon=True)
        thread.start()
        original = sources._client

        def isolated():
            client = original()

            def redirect(request):
                assert str(request.url) == "https://rss.arxiv.org/atom/cs.LG"
                request.url = httpx.URL(f"http://127.0.0.1:{receiver.server_port}/atom/cs.LG")

            client.event_hooks["request"].append(redirect)
            return client

        monkeypatch.setattr(sources, "_client", isolated)
        try:
            yield s
        finally:
            s.done.set()
            receiver.shutdown()
            thread.join(3)


def external(s, **opts):
    enable_lab(s, **opts)
    return sub(s, category="cs.LG", confirm_public=True)


def test_E10_revoke_during_real_io_keeps_charge_but_discards_result(channel):
    s = channel
    external(s)
    s.done.clear()
    with ThreadPoolExecutor(1) as pool:
        result = pool.submit(poll, s)
        assert s.ready.wait(3)
        sub(s, 1, False)
        s.done.set()
        assert result.result(5)["status"] == "skipped"
    assert not view(s)["items"] and not poll(s, 2)["created"]
    assert len(s.feed_hits) == 1 and s.account.view()["usage"]["requests"] == 1
