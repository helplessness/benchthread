"""P4-A. Independent job stores, named site, device handshake and approved Job Protocol."""

import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

import pytest
from test_devices import Device

from tcode_agent.maintenance import runtime
from tcode_agent.protocol.compute import ROOT
from tcode_agent.server.compute import storage

EXAMPLES = Path(__file__).resolve().parents[2] / "examples/third_party_mcp"


def port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def config(home, bound=10231, *, files=False, **options):
    decl = "async-plugin/async-targets.json" if files else "json-async/plugin/async-targets.json"
    alias = "report" if files else "numbers"
    row = dict(
        id=alias,
        revision="r1",
        instance="local-1",
        declaration=str(EXAMPLES / decl),
        plugin_target="compute" if files else "sum",
        tool="predict" if files else "sum_numbers",
        members={"lab": ["*"]},
        external=True,
        url=f"http://127.0.0.1:{bound}/mcp",
    )
    data = dict(version=1, revision="p1", queue=6, parallel=3, per_user=3, targets=[row])
    data.update(options)
    path = home / "compute.json"
    path.write_text(json.dumps(data))
    path.chmod(0o600)
    return dict(TCODE_SITE_COMPUTE=str(path))


def call(who, route, payload=None, status=200):
    headers = getattr(who, "auth", None) or who.headers
    result = who.client.request(
        "GET" if payload is None else "POST", ROOT + "/" + route, headers=headers, json=payload
    )
    assert result.status_code == status, (route, result.status_code, result.text[:260])
    return result.json()


def data(who, key="req-1", target="numbers", **overrides):
    info = call(who, "targets/" + target)
    body = dict(
        request_id=key,
        digest_profile="jcs-v1",
        target_id=target,
        target_version=info["target_version"],
        contract_digest=info["contract_digest"],
        output_contract=info["output"]["contract"],
        parameters={"numbers": [7, 4]},
        origin_ref="project-v1",
        inputs=[],
    )
    return {**body, **overrides}


def action(row, op="op-1", **kw):
    return {
        **dict(expected_revision=row["revision"], operation_id=op, attempt=row["attempt"], action="cancel"),
        **kw,
    }


def select(path, sql, *values):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        return [dict(x) for x in db.execute(sql, values)]


def wait(ok, timeout=12):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        if ok():
            return
        time.sleep(0.08)
    assert ok()


@contextmanager
def service(home, relay=None, bound=None, *, abrupt=False, token=None):
    bound = bound or port()
    db = home / "sum.sqlite"
    args = [sys.executable, "-IB", str(EXAMPLES / "json-async/server.py")]
    env = dict(
        HOME=str(home),
        TMPDIR=str(home),
        PATH=os.environ["PATH"],
        JSON_ASYNC_PORT=str(bound),
        JSON_ASYNC_DB=str(db),
        PYTHON_KEYRING_BACKEND="keyring.backends.fail.Keyring",
    )
    if token:
        env["JSON_ASYNC_TOKEN"] = token
    if relay:
        env.update(
            EXAMPLE_MCP_TOKEN=relay.secret,
            EXAMPLE_SITE_FILES=relay.url,
            EXAMPLE_AUTH_MODE="station",
            EXAMPLE_DATA_ROOT=str(home / "execution"),
            EXAMPLE_PORT=str(bound),
            TMCP_ARTIFACT_SERVICE_ID="lab",
        )
        # Keep the public worker's sys.path independent of any installed TCode package.
        args = [sys.executable, "-B", str(EXAMPLES / "remote_server.py")]
        db = home / "execution/jobs.sqlite"
    with (home / "sum.log").open("w") as out:
        proc = subprocess.Popen(args, env=env, cwd=home, stdout=out, stderr=out)
        try:

            def ready():
                assert proc.poll() is None, (home / "sum.log").read_text()[-240:]
                with socket.socket() as client:
                    return client.connect_ex(("127.0.0.1", bound)) == 0

            wait(ready, 20)
            yield bound, db
        finally:
            # Stop only this fixture's worker. A graceful MCP drain can run a second
            # retry before the restart fault we intended to exercise.
            if abrupt:
                proc.kill()
            else:
                proc.terminate()
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def test_loopback_sum_disconnect_reconnect(sites, tmp_path):
    with service(tmp_path) as (bound, db):
        settings = config(tmp_path, bound)
        with sites(**settings) as s:
            user = s.owner()
            desktop = Device(s, user).connect()
            body = data(desktop)
            accepted = call(desktop, "jobs", body, 201)
            assert accepted["revision"] == 1 and accepted["allowed_actions"] == []
            key = accepted["execution_id"]
            assert call(user, "jobs", body)["execution_id"] == key
            assert (
                call(user, "jobs", {**body, "parameters": {"numbers": [0]}}, 409)["reason_code"]
                == "idempotency_conflict"
            )
            user.call("auth/logout")
            path = s.root / storage.STATION
            wait(lambda: select(path, "SELECT execution_id FROM station_usage WHERE execution_id=?", key))
            calls = select(db, "SELECT * FROM executions")
            rows = select(s.root / storage.GATEWAY, "SELECT * FROM jobs")
            assert len(rows) == len(calls) == 1
            gateway = json.loads(rows[0]["data"])
            assert gateway["remote_id"] == calls[0]["job_id"]
            assert select(db, "SELECT request_id FROM jobs")[0]["request_id"] == gateway["job_id"]
            assert not (s.root / ".tcode/site-files").exists()
            print(
                "P4_REAL",
                json.dumps(
                    dict(
                        execution_id=key,
                        gateway=rows[0]["id"],
                        remote=calls[0]["job_id"],
                        accepted=accepted["accepted_ms"],
                        run=gateway["run_id"],
                        started=calls[0]["started_ms"],
                        phase=gateway["send_phase"],
                        count=len(calls),
                    )
                ),
            )
        with sites(**settings) as s:
            who = s.owner()
            row = call(who, "requests/req-1")
            assert row["result"] == {"sum": 11} and row["execution_state"] == "succeeded"
            assert call(who, "jobs/" + key) == row == call(who, "jobs", body)
            assert call(who, "jobs", data(who, "req-2"), 201)["source"] == "site"
            wait(lambda: len(select(db, "SELECT * FROM executions")) == 2)
            assert (
                call(who, "jobs/" + key + "/actions", action(row), 422)["reason_code"]
                == "unsupported_capability"
            )
            assert not (s.root / ".tcode/site-files").exists()


@contextmanager
def file_relay():
    """No interactive traffic. Bridge only the worker's HTTP requests into the ASGI app."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from types import SimpleNamespace

    channel = SimpleNamespace(
        secret=uuid4().hex, client=None, traffic=[], drop=None, block=None, unavailable=None, keys=[]
    )

    class Worker(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            assert self.path.startswith("/api/v1/space/") and self.headers.get(
                "x-artifact-token", ""
            ).startswith(("work.", "renew."))
            assert not any(k in self.headers for k in ("cookie", "authorization", "x-tcode-csrf"))
            headers = {
                k: v
                for k, v in self.headers.items()
                if k.lower() in ("content-type", "x-artifact-token", "x-artifact-part", "accept-encoding")
            }
            body = self.rfile.read(int(self.headers["content-length"]))
            if not channel.client or self.path.endswith("/" + str(channel.block)):
                self.send_error(503)
                return
            if self.path.endswith("/" + str(channel.unavailable)):
                channel.unavailable = None
                channel.traffic.append(("outage", 503, 0, time.time_ns() // 1_000_000))
                self.send_error(503)
                return
            reply = channel.client.post(self.path, content=body, headers=headers)
            op = self.path.rsplit("/", 1)[-1]
            if op == "renew" and reply.status_code == 200 and "credential" in reply.json():
                channel.keys.append(reply.json()["credential"])
            channel.traffic.append((op, reply.status_code, len(body), time.time_ns() // 1_000_000))
            if op == channel.drop:
                channel.drop = None
                self.close_connection = True
                return
            self.send_response(reply.status_code)
            self.send_header("content-type", reply.headers.get("content-type", "application/octet-stream"))
            self.send_header("content-length", str(len(reply.content)))
            self.end_headers()
            self.wfile.write(reply.content)

    with ThreadingHTTPServer(("127.0.0.1", 0), Worker) as server:
        channel.url = "http://127.0.0.1:" + str(server.server_port)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield channel
        finally:
            server.shutdown()
            thread.join()


def set_target(home, **updates):
    path = home / "compute.json"
    value = json.loads(path.read_bytes())
    value["targets"][0].update(updates)
    path.write_text(json.dumps(value))


def filedata(who, key="r1", delay=1):
    from test_site_files import operation, upload

    from tcode_agent.protocol.compute import input_fact

    source = upload(who, b"EXAMPLE-FILE", key + ".txt")
    proof = operation(who, "stat", binding=operation(who, "open")["binding"], ref=source)
    brief = dict(kind="artifact", artifact_id=source["artifact_id"])
    return data(
        who,
        key,
        "report",
        inputs=[input_fact("/input_file", proof)],
        parameters=dict(input_file=brief, delay_seconds=delay),
    )


def published(s, key):
    return select(
        s.root / storage.STATION,
        "SELECT execution_id,updated_ms FROM dispatch_attempt WHERE execution_id=? AND publication_state='published'",
        key,
    )


def file_config(home, relay, bound):
    settings = config(home, bound, files=True)
    set_target(home, token_env="TCODE_COMPUTE_DEMO")
    return {**settings, "TCODE_COMPUTE_DEMO": relay.secret, "TCODE_SITE_FILES": "lab"}


def test_file_worker_finishes_before_first_read(sites, tmp_path, monkeypatch):
    from test_site_files import operation

    with file_relay() as relay, service(tmp_path, relay) as (bound, db):
        settings = file_config(tmp_path, relay, bound)
        with sites(**settings) as s:
            relay.client = s.client()
            user = s.owner()
            user.create("other@example.test")
            device = Device(s, user).connect()
            body = filedata(device)
            receipt = call(device, "jobs", body, 201)
            key = receipt["execution_id"]
            wait(lambda: call(device, "requests/r1")["handoff_state"] == "independent")
            user.call("auth/logout")
            absent = time.time_ns() // 1_000_000
            wait(lambda: published(s, key))
            wait(lambda: select(db, "SELECT 1 FROM jobs WHERE status='completed'"))
            [activity] = select(db, "SELECT * FROM activity")
            assert activity["executions"] == 1 and activity["stops"] == 0
            assert not select(db, "SELECT 1 FROM worker_files")
            assert activity["output"] == key
            [write] = [t for t in relay.traffic if t[0] == "seal"]
            assert all(t[1] == 200 for t in relay.traffic)
            first = time.time_ns() // 1_000_000
            assert absent <= activity["computed_ms"] <= write[3] <= activity["finished_ms"] <= first
            print(
                "P4_AUTONOMOUS",
                json.dumps(
                    dict(
                        **activity,
                        disconnected=absent,
                        seal=write[3],
                        first_read=first,
                        publication=published(s, key)[0],
                        worker_http=relay.traffic,
                    )
                ),
            )
            intruder = s.web("other@example.test")
            for path in ("requests/r1", "jobs/" + key, "jobs/" + key + "/artifacts", "jobs/" + key + "/events"):
                call(intruder, path, status=404)
            call(intruder, "jobs/" + key + "/actions", action(receipt), 404)
            assert not call(intruder, "jobs")["jobs"]
            same = s.owner()
            existing = call(same, "requests/r1")
            assert existing["execution_id"] == key and existing["result_available"]
            assert existing["continuation_ready"] is True
            out = call(same, "jobs/" + key + "/artifacts")
            assert out["verification"] == "registered" and out["conclusion"] == "unconfirmed"
            for actor in (intruder, same):
                params = dict(ref=out["ref"], binding=operation(actor, "open")["binding"], index=0, offset=0)
                if actor is intruder:
                    operation(actor, "read", 404, **params)
                else:
                    assert operation(actor, "read", **params) == b"EXAMPLE-FILE"
            # A cached job ref must not outlive the target ACL, even in personal
            # file APIs. The member's unrelated uploads and receipt stay intact.
            binding = params["binding"]
            assert operation(same, "list", binding=binding, name=key)["entries"][0]["ref"] == out["ref"]
            set_target(tmp_path, members={"lab": ["different-user"]})
            call(same, "jobs/" + key, status=404)
            for op in ("stat", "read", "verify", "delete"):
                operation(same, op, 404, **params)
            assert not operation(same, "list", binding=binding, name=key)["entries"]
            [own] = operation(same, "list", binding=binding)["entries"]
            assert own["name"] == "r1.txt"
            assert operation(same, "read", **{**params, "ref": own["ref"]}) == b"EXAMPLE-FILE"
            set_target(tmp_path, members={"lab": ["*"]})
            assert operation(same, "read", **params) == b"EXAMPLE-FILE"
            assert call(same, "jobs", body) == existing
            assert len(select(db, "SELECT * FROM activity")) == 1
            assert len(select(s.root / storage.STATION, "SELECT * FROM station_usage")) == 1

        with sites(**settings, TCODE_SITE_COMPUTE_PAUSED="1") as s:
            # A cold, projection-only restart cannot create owners or file tables, even on denial.
            import hashlib

            who = s.owner()
            sources = [
                s.root / storage.STATION,
                s.root / storage.GATEWAY,
                db,
                *sorted((s.root / ".tcode/site-files").rglob("*.sqlite3")),
            ]

            def files():
                return [hashlib.sha256(p.read_bytes()).hexdigest() for p in sources]

            prior = files()
            before = select(s.root / ".tcode/auth.sqlite", "SELECT * FROM site_file_permissions ORDER BY user")
            with monkeypatch.context() as m:
                from tcode_agent.server import site_files

                m.setattr(site_files, "_repo", lambda *args: pytest.fail("read attempted initialization"))
                for _ in range(3):
                    # Pausing dispatch withdraws the right to continue locally.
                    # The registered result and every other fact stay readable.
                    paused = {k: v for k, v in existing.items() if k != "continuation_ready"}
                    assert call(who, "jobs")["jobs"] == [paused]
                    assert call(who, "jobs/" + key + "/artifacts") == out
                policy = tmp_path / "blocked-policy.json"
                policy.write_text("{}")
                m.setenv("TCODE_SITE_FILE_POLICY", str(policy))
                hidden = call(who, "requests/r1")
                assert not hidden["result_available"] and "artifact" not in hidden
                call(who, "jobs/" + key + "/artifacts", status=404)
            assert files() == prior
            assert before == select(
                s.root / ".tcode/auth.sqlite", "SELECT * FROM site_file_permissions ORDER BY user"
            )
            print("P4_COLD_GET", json.dumps(dict(hashes=prior, repeats=3, new_writes=0, denied=True)))
            operation(who, "delete", binding=operation(who, "open")["binding"], ref=out["ref"])
            missing = call(who, "requests/r1")
            assert not missing["result_available"] and "artifact" not in missing
            assert missing["execution_id"] == key and missing["execution_state"] == "succeeded"
            assert runtime.current().compute.paused
            assert len(select(db, "SELECT * FROM activity")) == 1


@pytest.mark.parametrize("restart", [False, True])
def test_late_seal_confirms_only_original_pending_output(sites, tmp_path, monkeypatch, restart):
    from tcode_agent.server.compute import dispatch

    monkeypatch.setattr(dispatch, "RETRY_LIMIT", 1)
    with file_relay() as relay, service(tmp_path, relay) as (bound, db):
        settings = file_config(tmp_path, relay, bound)
        with sites(**settings) as s:
            relay.client = s.client()
            relay.block = "seal"
            device = Device(s, s.owner()).connect()
            key = call(device, "jobs", filedata(device, delay=0), 201)["execution_id"]
            wait(lambda: select(
                s.root / storage.STATION,
                """SELECT 1 FROM dispatch_attempt WHERE execution_id=? AND execution_state='succeeded'
                   AND publication_state='pending' AND queue_state='reconcile' AND next_ms IS NULL""", key
            ))
            assert not published(s, key)
            if restart:
                # Leave worker access open but lose the in-process wakeup.
                monkeypatch.setattr(runtime.current().compute, "_resume_confirmed_closures", lambda: None)
            relay.block = None
            wait(lambda: select(db, "SELECT 1 FROM jobs WHERE status='completed'"))
            if not restart:
                wait(lambda: published(s, key), timeout=4)
            else:
                assert not published(s, key)
        with sites(**settings) as restored:
            wait(lambda: published(restored, key), timeout=4)
            [usage] = select(restored.root / storage.STATION, "SELECT * FROM station_usage")
            assert usage["execution_id"] == key and usage["executions"] == 1 and usage["output_bytes"] > 0
            assert select(db, "SELECT executions FROM activity") == [{"executions": 1}]


@pytest.mark.parametrize("drop", ["read", "part", "seal"])
def test_worker_recovers_interrupted_phase(sites, tmp_path, drop):
    from test_site_files import operation
    from tcode_agent.server.compute.sessions import _issue

    link = dict(workspace_id="demo", session_id="one")

    with file_relay() as relay:
        bound = port()
        settings = file_config(tmp_path, relay, bound)
        with sites(**settings) as s:
            relay.client = s.client()
            d = Device(s, s.owner()).connect()
            relay.drop = drop
            with service(tmp_path, relay, bound, abrupt=True) as (_, db):
                body = filedata(d, delay=0)
                key = call(d, "jobs", body, 201)["execution_id"]
                wait(lambda: relay.drop is None)
                wait(lambda: select(db, "SELECT 1 FROM jobs WHERE ready_at>?", time.time() + 0.2))
                [before] = select(db, "SELECT executions FROM activity")
                assert before["executions"] == (0 if drop == "read" else 1)
                if drop == "part":
                    wait(
                        lambda: select(
                            s.root / storage.STATION,
                            "SELECT 1 FROM dispatch_attempt WHERE execution_state='succeeded' AND publication_state='pending'",
                        )
                    )
                    assert select(s.root / storage.STATION, "SELECT executions FROM station_usage") == [
                        {"executions": 1}
                    ]
            if drop == "part":
                pending = _issue(call(d, "requests/r1"), link)
                assert "正在保存" in pending["result_summary"]
                assert "artifact_catalog" not in pending["workspace"]
            split = len(relay.traffic)
            assert [p[0] for p in relay.traffic].count("renew") == 1, relay.traffic
            d.adopt(d.refresh())
            if drop == "read":
                # A storage outage after computation within the second worker
                # does not invalidate its fresh credential or justify a new job.
                relay.unavailable = "part"
            with service(tmp_path, relay, bound):
                wait(lambda: select(db, "SELECT 1 FROM jobs WHERE status='completed'"))
                wait(lambda: published(s, key))
                after = call(d, "requests/r1")
                assert after["execution_id"] == key and after["artifact"]["count"] == 2
                assert "可按需下载" in _issue(after, link)["result_summary"]
                [activity] = select(db, "SELECT * FROM activity")
                assert activity["executions"] == 1
                assert [p[0] for p in relay.traffic].count("seal") == 1
                assert relay.unavailable is None
                assert [p[0] for p in relay.traffic[split:]].count("renew") == 1, json.dumps(relay.traffic)
                assert after == call(d, "jobs", body)
                if drop != "seal":
                    assert len(set(relay.keys)) == 2
                    denied = relay.client.post(
                        "/api/v1/space/open", headers={"X-Artifact-Token": relay.keys[0]}, json={}
                    )
                    assert denied.status_code in (401, 403)
                [usage] = select(s.root / storage.STATION, "SELECT * FROM station_usage")
                assert usage["executions"] == 1 and usage["output_bytes"] == after["artifact"]["size"]
                assert len(operation(d, "list", binding=operation(d, "open")["binding"])["entries"]) == 2
                print(
                    "P4_PUBLISH_RESUME",
                    json.dumps(
                        dict(
                            drop=drop,
                            initial=before,
                            after=activity,
                            usage=usage,
                            traffic=relay.traffic,
                            restart_at=split,
                        )
                    ),
                )


def test_concurrent_submit_and_cancel_file(sites, tmp_path):
    import concurrent.futures

    from test_site_files import operation

    with file_relay() as relay, service(tmp_path, relay) as (bound, db):
        with (
            sites(**file_config(tmp_path, relay, bound)) as s,
            concurrent.futures.ThreadPoolExecutor(2) as pool,
        ):
            relay.client = s.client()
            user = s.owner()
            a = Device(s, user).connect()
            b = Device(s, user).connect()
            body = filedata(a, delay=60)

            def submit(actor):
                r = actor.client.post(ROOT + "/jobs", headers=actor.auth, json=body)
                return r.status_code, r.json()

            submissions = list(pool.map(submit, (a, b)))
            assert sorted(x[0] for x in submissions) == [200, 201]
            key = submissions[0][1]["execution_id"]
            assert submissions[1][1]["execution_id"] == key
            wait(lambda: call(a, "requests/r1")["execution_state"] == "running")
            row = call(b, "requests/r1")
            op = action(row)
            route = "jobs/" + key + "/actions"
            input_ref = body["inputs"][0]["ref"]
            binding = operation(a, "open")["binding"]
            operation(a, "delete", 409, binding=binding, ref=input_ref)
            first, second = pool.map(lambda who: call(who, route, op), (a, b))
            assert first["revision"] == second["revision"]
            wait(lambda: call(a, "requests/r1")["execution_state"] == "cancelled")
            decision = call(b, route + "/op-1")
            assert decision == call(a, route, op) and decision["decision"] == "confirmed"
            call(a, route, {**op, "attempt": 2}, 409)
            call(b, route, {**op, "operation_id": "op2"}, 409)
            [activity] = select(db, "SELECT * FROM activity")
            assert activity["stops"] == 1 and activity["executions"] == 0
            assert not select(s.root / storage.STATION, "SELECT * FROM station_usage")
            assert not relay.traffic
            operation(a, "delete", binding=binding, ref=input_ref)
            print(
                "P4_CANCEL",
                json.dumps(dict(job=activity, decision=decision, submits=[x[0] for x in submissions])),
            )


@pytest.mark.parametrize("cut", ["leased", "prepared", "handoff", "responded"])
def test_unattended_restart_through_public_worker(sites, tmp_path, cut):
    """E70 stops the supervisor, then lets a fresh one run without a single user query."""
    import threading

    from tcode_agent.server.compute.catalog import Rejected

    interrupted = threading.Event()
    with service(tmp_path) as (port_, worker):
        settings = config(tmp_path, port_)
        with sites(**settings) as s:
            user = s.owner()
            agent = runtime.current().compute

            def suspend(name, key):
                if cut == name:
                    agent.paused = True
                    interrupted.set()
                    raise Rejected(503, "site_unavailable")

            agent.before = suspend
            body = data(user)
            job = call(user, "jobs", body, 201)
            assert interrupted.wait(8)
            state = s.root / storage.STATION
            gateway = s.root / storage.GATEWAY
            assert len(select(worker, "SELECT * FROM jobs")) == (cut == "responded")
            old = select(gateway, "SELECT id FROM jobs")
            assert len(old) == (cut in ("prepared", "responded"))
            if cut == "responded":
                assert json.loads(select(gateway, "SELECT data FROM jobs")[0]["data"])["send_phase"] == "intent"
            [initial] = select(state, "SELECT run_id,downstream_ref FROM dispatch_attempt")
            assert bool(initial["downstream_ref"]) == (cut != "leased")
        with sites(**settings) as s:

            def terminal():
                expected = "reconcile" if cut == "handoff" else "done"
                return select(state, "SELECT 1 FROM dispatch_attempt WHERE queue_state=?", expected)

            wait(terminal)
            [row] = select(state, "SELECT * FROM dispatch_attempt")
            calls = select(worker, "SELECT * FROM executions")
            links = select(gateway, "SELECT id FROM jobs")
            assert initial["run_id"] == row["run_id"] and job["execution_id"] == row["execution_id"]
            if cut == "handoff":
                wait(lambda: select(state, "SELECT 1 FROM dispatch_attempt WHERE retries>=2"))
                assert row["check_state"] == "unknown"
                assert not select(worker, "SELECT * FROM executions") and not links
                assert select(state, "SELECT 1 FROM reservation WHERE released_ms IS NULL")
            else:
                assert row["execution_state"] == "succeeded"
                assert row["remote_id"] == calls[0]["job_id"]
                assert len(links) == len(calls) == len(select(state, "SELECT * FROM station_usage")) == 1
                assert not old or old == links
            print(
                "P4_UNATTENDED",
                json.dumps(
                    dict(
                        cut=cut,
                        request=job["request_id"],
                        execution=row["execution_id"],
                        run_id=row["run_id"],
                        gateway=links,
                        calls=calls,
                        check=row["check_state"],
                        state=row["execution_state"],
                        before_first_access=True,
                    )
                ),
            )
            assert call(s.owner(), "jobs", body)["execution_id"] == job["execution_id"]


def test_example_registry_and_live_contract(sites, tmp_path):
    token = uuid4().hex
    with service(tmp_path, token=token) as (bound, db):
        registry = json.loads((EXAMPLES / "site-compute.example.json").read_bytes())
        path = tmp_path / "site-compute.json"
        for entry in registry["targets"]:
            entry["declaration"] = str(EXAMPLES / entry["declaration"])
        numbers = registry["targets"][0]
        numbers["url"] = f"http://127.0.0.1:{bound}/mcp"
        path.write_text(json.dumps(registry))
        path.chmod(0o600)
        with sites(TCODE_SITE_COMPUTE=str(path), TCODE_COMPUTE_SUM=token, TCODE_COMPUTE_DEMO=uuid4().hex) as s:
            user = s.owner()
            assert call(user, "targets")["targets"] == []
            for entry in registry["targets"]:
                entry["members"] = {"lab": [user.uid]}
            path.write_text(json.dumps(registry))
            catalog = call(user, "targets")["targets"]
            assert [t["target_id"] for t in catalog] == ["numbers", "report"]
            assert token not in json.dumps(catalog) and "127.0.0.1" not in json.dumps(catalog)
            device = Device(s, user).connect()
            assert not call(device, "targets")["targets"]
            bad = tmp_path / "bad.json"
            original = numbers["declaration"]
            declaration = json.loads(Path(original).read_bytes())
            methods = declaration["targets"][0]["execution"]
            # Both tools exist, but their wire signatures cannot be interchanged.
            methods["submitTool"], methods["statusTool"] = methods["statusTool"], methods["submitTool"]
            bad.write_text(json.dumps(declaration))
            numbers["declaration"] = str(bad)
            path.write_text(json.dumps(registry))
            error = call(user, "jobs", data(user), 422)
            assert error["reason_code"] == "invalid_contract"
            assert not select(db, "SELECT * FROM jobs") and not call(user, "jobs")["jobs"]
            numbers.update(declaration=original, external=True)
            path.write_text(json.dumps(registry))
            req = data(device, "valid")
            row = call(device, "jobs", req, 201)
            wait(lambda: select(s.root / storage.STATION, "SELECT 1 FROM station_usage"))
            after = call(user, "requests/valid")
            assert after["execution_id"] == row["execution_id"] and after["result"] == {"sum": 11}
            assert len(select(db, "SELECT * FROM executions")) == 1
            print(
                "P4_EXAMPLE",
                json.dumps(
                    dict(
                        eligible=len(catalog),
                        external=1,
                        invalid=error["reason_code"],
                        started=after["started_ms"],
                        result=after["result"],
                        executions=1,
                    )
                ),
            )
