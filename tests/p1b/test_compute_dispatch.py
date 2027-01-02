"""P4-A fault boundary tests. Real ASGI admission, durable supervisor and Job Protocol.
Only the far end of the MCP transport and the two clocks are controlled here.
"""

import asyncio
import json
import shutil
from contextlib import contextmanager

import pytest
from test_compute import (
    EXAMPLES,
    action,
    call,
    config,
    data,
    filedata,
    select,
    set_target,
)

from tcode_agent.maintenance import runtime
from tcode_agent.server.compute import storage
from tcode_agent.server.compute.dispatch import Dispatcher
from tcode_agent.server.compute.gateway import Gateway


class PowerCut(Exception):
    pass


class Lab:
    t = 0
    begin = 0
    remote = "running"
    stop = "cancelled"
    timeout = None
    hook = None
    real_files = False

    def __init__(self, home, sites):
        self.home, self.sites = home, sites
        self.events = []
        self.sent = {}
        self.results = {}
        self.cfg = config(home)
        self.path = home / "compute.json"

    def setup(self, cancel=True, lookup=True, **kw):
        decl = json.loads((EXAMPLES / "json-async/plugin/async-targets.json").read_bytes())
        target = decl["targets"][0]
        if cancel:
            target["execution"]["cancelTool"] = "test_cancel"
        else:
            target["execution"].pop("cancelTool", None)
        if lookup:
            target["execution"]["lookupTool"] = "test_lookup"
        else:
            target["execution"].pop("lookupTool", None)
        self.declaration = self.home / "declaration.json"
        self.declaration.write_text(json.dumps(decl))
        set_target(self.home, declaration=str(self.declaration), **kw)

    def count(self, name):
        return len([r for r in self.events if r[0] == name])

    @contextmanager
    def server(self, name="lab", **kwargs):
        with self.sites(name, **{**self.cfg, **kwargs}) as s:
            self.site = s
            self.svc = getattr(runtime.current(), "compute", None)
            if self.svc:
                self.svc.clock = lambda: self.t
            self.station = s.root / storage.STATION
            self.gateway = s.root / storage.GATEWAY
            yield s

    def jobs(self):
        return [json.loads(r["data"]) for r in select(self.gateway, "SELECT * FROM jobs")]

    def rows(self):
        return select(self.station, storage.JOIN + "ORDER BY r.rowid")

    def usage(self):
        return select(self.station, "SELECT * FROM station_usage")

    def held(self):
        return len(select(self.station, "SELECT * FROM reservation WHERE released_ms IS NULL"))

    def run(self, cut="", *, required=True, step=0, only=None):
        self.t += step
        service = self.svc
        lease = service.claim(only=only)
        if not required and not lease:
            return False
        assert lease
        old = service.before

        def stop(name, key):
            if self.hook:
                self.hook(name, key)
            if name == cut:
                raise PowerCut(name)

        service.before = stop
        try:
            portal = self.site.client().portal
            if cut:
                with pytest.raises(PowerCut, match=cut):
                    portal.call(service.advance, lease)
            else:
                portal.call(service.work, lease)
            return lease
        finally:
            service.before = old

    def tick(self, n=1, step=1000):
        for _ in range(n):
            self.run(required=False, step=step)

    def trace(self, case):
        print(
            "P4_CASE",
            json.dumps(
                dict(
                    case=case,
                    clock=self.t,
                    held=self.held(),
                    usage=len(self.usage()),
                    receipts=[
                        {
                            k: r[k]
                            for k in (
                                "execution_id",
                                "run_id",
                                "execution_state",
                                "check_state",
                                "stop_origin",
                                "handoff_state",
                                "reason_code",
                                "revision",
                                "queue_state",
                            )
                        }
                        for r in self.rows()
                    ],
                    gateway=[
                        {
                            k: r.get(k)
                            for k in (
                                "job_id",
                                "remote_id",
                                "intent_ms",
                                "started_ms",
                                "run_deadline_ms",
                                "status",
                                "send_phase",
                                "stop_phase",
                                "stop_origin",
                            )
                        }
                        for r in self.jobs()
                    ],
                    calls=[(e[0], e[1]) for e in self.events],
                )
            ),
        )


@pytest.fixture
def rig(sites, tmp_path, monkeypatch):
    test = Lab(tmp_path, sites)
    test.setup()

    async def idle(service):
        await asyncio.Future()

    invoke = Gateway.invoke

    async def remote(gateway, target, context, timeout, method, args, *, headers=None, before=None):
        if getattr(test, "live", False) or test.real_files and target.files:
            return await invoke(gateway, target, context, timeout, method, args, headers=headers, before=before)
        if before:
            await before()
        test.events.append((method, test.t, args, context, timeout))
        if method == "describe":
            return target.info
        if method == "submitTool":
            rid = args["request_id"]
            assert rid not in test.sent
            test.sent[rid] = "remote-" + rid
            test.results[test.sent[rid]] = sum(args["arguments"].get("numbers", []))
        if method == "lookupTool" and getattr(test, "empty_lookup", False):
            return {}
        if test.timeout == method:
            raise TimeoutError("lost response")
        if method in ("submitTool", "lookupTool"):
            rid = args["request_id"]
            if rid not in test.sent:
                raise ValueError("no received order")
            return dict(request_id=rid, job_id=test.sent[rid], status="queued")
        assert args["job_id"] in test.sent.values()
        if method == "resultTool":
            return {"sum": test.results[args["job_id"]]}
        assert method in ("cancelTool", "statusTool")
        flag = test.stop if method == "cancelTool" else test.remote
        return dict(
            job_id=args["job_id"],
            executions=getattr(test, "execution_count", 1),
            started_ms=test.begin,
            **(flag if isinstance(flag, dict) else dict(status=flag)),
        )

    monkeypatch.setattr(Dispatcher, "run", idle)
    monkeypatch.setattr(Gateway, "invoke", remote)
    return test


def test_empty_lookup_after_lost_acceptance_is_retried_without_resubmission(rig):
    rig.remote = "completed"
    with rig.server() as s:
        who = s.owner()
        body = data(who)
        original = call(who, "jobs", body, 201)
        rig.run("responded")
    with rig.server() as s:
        rig.empty_lookup = True
        rig.tick(2)
        assert rig.count("lookupTool") >= 1 and rig.held() and not rig.usage()
        assert call(s.owner(), "jobs", body)["execution_id"] == original["execution_id"]
        rig.empty_lookup = False
        rig.tick(6)
        assert rig.rows()[0]["execution_state"] == "succeeded"
        assert rig.count("submitTool") == len(rig.usage()) == 1 and not rig.held()


def test_reject_missing_gateway_or_stale_authority(rig):
    with rig.server() as s:
        user = s.owner()
        call(user, "jobs", data(user), 201)
        rig.run("prepared")
    tmp = rig.home / "gateway-offline"
    rig.gateway.rename(tmp)
    with rig.server() as s:
        user = s.owner()
        assert call(user, "requests/req-1")["check_state"] == "unknown"
        call(user, "jobs", data(user, "req-2"), 503)
        assert not rig.gateway.exists()
    tmp.rename(rig.gateway)
    set_target(rig.home, members={"lab": []})
    with rig.server() as s:
        rig.tick()
        user = s.owner()
        call(user, "requests/req-1", status=404)
        assert not call(user, "jobs")["jobs"]
        assert not rig.sent and rig.held()
        rig.trace("authority-withdrawn")


def test_permissions_capacity_and_per_user_slots(rig, monkeypatch):
    rig.cfg = config(rig.home, queue=3, per_user=2, parallel=2, user_parallel=1)
    rig.setup()
    with rig.server() as s:
        a = s.owner()
        a.create("b@example.test")
        b = s.web("b@example.test")
        one = data(a)
        with monkeypatch.context() as m:
            from collections import namedtuple

            m.setattr(shutil, "disk_usage", lambda _: namedtuple("Disk", "free")(16))
            assert call(a, "jobs", one, 429)["reason_code"] == "capacity_exceeded"
        assert not rig.rows() and not rig.jobs() and not rig.held()
        set_target(rig.home, members={"lab": [b.uid]})
        call(a, "jobs", one, 403)
        assert not call(a, "targets")["targets"]
        set_target(rig.home, members={"lab": ["*"]})
        a1 = call(a, "jobs", one, 201)
        call(a, "jobs", data(a, "req-2"), 201)
        call(a, "jobs", data(a, "req-3"), 429)
        b1 = call(b, "jobs", one, 201)
        assert b1["execution_id"] != a1["execution_id"]
        assert b1["request_digest"] != a1["request_digest"]
        call(b, "jobs", data(b, "req-2"), 429)
        rig.run()
        rig.run()
        assert not rig.svc.claim()
        assert len(rig.jobs()) == rig.count("submitTool") == 2 and rig.held() == 3
        assert [r["execution_state"] for r in rig.rows()] == ["dispatching", "queued", "dispatching"]
        assert call(a, "jobs", one)["execution_id"] == a1["execution_id"]
        rig.trace("queue-limits")


def test_file_quota_and_transaction_rollback(rig, monkeypatch):
    """A file pin, output reservation and acceptance have one commit or none."""
    from test_site_files import operation

    rig.cfg = config(rig.home, files=True)
    set_target(rig.home, token_env="TCODE_COMPUTE_DEMO")
    values = dict(TCODE_SITE_FILES="lab", TCODE_COMPUTE_DEMO="fixture")
    with rig.server(**values) as s:
        a = s.owner()
        body = filedata(a)
        [db] = list((s.root / ".tcode/site-files/owners").glob("*/artifacts.sqlite3"))

        def totals():
            return [
                len(select(db, "SELECT * FROM " + table))
                for table in ("space_pins", "space_reservations", "space_jobs")
            ] + [len(rig.rows()), rig.held()]

        assert totals() == [0, 0, 0, 0, 0]
        from tcode_artifacts import space_store

        with monkeypatch.context() as m:
            m.setattr(space_store, "capacity", lambda *a, **kw: (0, 999999))
            assert call(a, "jobs", body, 429)["reason_code"] == "capacity_exceeded"
        assert totals() == [0, 0, 0, 0, 0]

        def drop(name, key):
            if name == "reserved":
                raise OSError("simulated pre-commit interruption")

        rig.svc.before = drop
        call(a, "jobs", body, 503)
        assert totals() == [0, 0, 0, 0, 0] and not rig.jobs()
        rig.svc.before = lambda *_: None
        accepted = call(a, "jobs", body, 201)
        assert totals() == [1, 1, 1, 1, 1]
        assert accepted == call(a, "jobs", body)
        assert totals() == [1, 1, 1, 1, 1]
        path = "jobs/" + accepted["execution_id"] + "/actions"
        with monkeypatch.context() as m:
            fn = rig.svc.unpin

            def cut(*args):
                fn(*args)
                raise OSError("simulated cancel interruption")

            m.setattr(rig.svc, "unpin", cut)
            call(a, path, action(accepted), 503)
        assert totals() == [1, 1, 1, 1, 1]
        assert accepted == call(a, "requests/r1")
        assert not select(rig.station, "SELECT * FROM station_action")
        held = operation(a, "open")["binding"]
        operation(a, "delete", 409, binding=held, ref=body["inputs"][0]["ref"])
    with rig.server(**values) as s:
        a = s.owner()
        assert totals() == [1, 1, 1, 1, 1]
        result = call(a, path, action(accepted))
        assert result == call(a, path, action(accepted))
        assert call(a, "requests/r1")["execution_state"] == "cancelled"
        assert totals() == [0, 0, 1, 1, 0] and not rig.jobs()
        assert select(db, "SELECT state FROM space_jobs") == [{"state": "revoked"}]
        operation(a, "delete", binding=operation(a, "open")["binding"], ref=body["inputs"][0]["ref"])
        rig.trace("reservation-atomic")
