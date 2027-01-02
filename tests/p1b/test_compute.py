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

from test_devices import Device

from tcode_agent.protocol.compute import ROOT
from tcode_agent.server.compute import storage

EXAMPLES = Path(__file__).resolve().parents[2] / "examples/third_party_mcp"


def port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def config(home, bound=10231, *, files=False, without_cancel=False, **options):
    decl = "async-plugin/async-targets.json" if files else "json-async/plugin/async-targets.json"
    if without_cancel:
        # Some scenarios explicitly exercise a target with no cancel operation.
        # Keep that capability fixed even if the runnable example adds one.
        definition = json.loads((EXAMPLES / decl).read_bytes())
        definition["targets"][0]["execution"].pop("cancelTool", None)
        decl = home / "no-cancel-target.json"
        decl.write_text(json.dumps(definition))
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
        settings = config(tmp_path, bound, without_cancel=True)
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
