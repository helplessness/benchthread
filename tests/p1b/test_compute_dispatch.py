"""P4-A fault boundary tests. Real ASGI admission, durable supervisor and Job Protocol.
Only the far end of the MCP transport and the two clocks are controlled here.
"""

import asyncio
import json
import shutil
import sqlite3
from contextlib import closing, contextmanager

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
from test_devices import Device

from tcode_agent.maintenance import runtime
from tcode_agent.server.compute import storage
from tcode_agent.server.compute.catalog import Rejected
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


@pytest.mark.parametrize("scheme,override,expected", [
    ("http://127.0.0.1:10231", {}, (10000, 10000, 10000)),
    ("https://compute.example", {}, (30000, 30000, 30000)),
    ("https://compute.example", {"query": 4000, "cancel": 6200}, (4000, 30000, 6200)),
    ("https://compute.example", {"submit": 10000}, (30000, 10000, 30000)),
])
def test_endpoint_network_budget_is_frozen_at_acceptance(rig, scheme, override, expected):
    # A remote discovery involves several requests before there can be a send intent.
    rig.setup(url=scheme + "/mcp")
    config = json.loads(rig.path.read_text())
    config["network_ms"] = override
    rig.path.write_text(json.dumps(config))
    with rig.server() as s:
        who = s.owner()
        body = data(who)
        key = call(who, "jobs", body, 201)["execution_id"]
        assert rig.events[0][0] == "describe" and rig.events[0][-1] == expected[0]
        limits = json.loads(rig.rows()[0]["approved_spec_ref"])["limits"]
        assert limits["network_ms"] == dict(zip(("query", "submit", "cancel"), expected))
        config["network_ms"] = {"submit": 5100, "query": 3300}
        rig.path.write_text(json.dumps(config))
        rig.run()
        assert rig.events[-1][0] == "submitTool" and rig.events[-1][-1] == expected[1]
        assert call(who, "jobs", body)["execution_id"] == key
        assert rig.count("describe") == rig.count("submitTool") == 1


@pytest.mark.parametrize("executions,reason,accepted", [
    (0, "invalid_arguments", True),
    (1, "invalid_arguments", False),
    (False, "invalid_arguments", False),
    (0, "file_grant_unavailable", True),
    (1, "file_grant_unavailable", False),
    (False, "file_grant_unavailable", False),
    (0, "provider_private_message", False),
])
def test_native_parameter_rejection_requires_a_confirmed_zero_count(rig, executions, reason, accepted):
    from tcode_agent.server.compute.completions import _continuation
    rig.remote = {"status": "failed", "reason_code": reason}
    rig.execution_count = executions
    with rig.server() as s:
        who = s.owner()
        key = call(who, "jobs", data(who), 201)["execution_id"]
        rig.run()
        rig.t += 2000
        rig.run()
        job = call(who, "jobs/" + key)
        assert job["execution_state"] == "failed" and rig.count("submitTool") == 1
        assert (job.get("reason_code") == reason) == accepted
        spec = dict(target=dict(label="Demo", tool="summary"), session=dict(session_id="test"))
        event = _continuation(job, spec, None)
        label = "未能取得本站文件授权" if reason == "file_grant_unavailable" else "参数未通过校验"
        assert (label in event["error_summary"]) == accepted
        assert "provider_private_message" not in str(event)
        assert rig.held() == 0
        if type(executions) is int and executions == 0:
            assert not rig.usage()
        else:
            assert [entry["executions"] for entry in rig.usage()] == [1]


@pytest.mark.parametrize("cut", ["accepted", "leased", "prepared", "intent", "responded", "ack", "terminal"])
def test_recover_from_cut_without_client(rig, cut):
    rig.remote = "completed"
    with rig.server() as s:
        who = s.owner()
        body = data(who)
        rig.svc.before = lambda name, key: (
            (_ for _ in ()).throw(PowerCut("accepted")) if (name == "accepted" and cut == name) else None
        )
        if cut == "accepted":
            with pytest.raises(PowerCut):
                call(who, "jobs", body, 201)
        else:
            call(who, "jobs", body, 201)
            if cut == "terminal":
                rig.run()
                rig.t = 500
            rig.run(cut)
        old = rig.svc
        [row] = rig.rows()
    with rig.server() as s:
        with pytest.raises(Rejected):
            old.claim()
        rig.tick(4)
        rig.trace("cut-" + cut)
        [end] = rig.rows()
        assert row["run_id"] == end["run_id"] and end["execution_id"] == row["execution_id"]
        if cut == "intent":
            assert rig.count("submitTool") == 0 and rig.held() == 1 and end["check_state"] == "unknown"
            assert not rig.usage()
        else:
            assert rig.count("submitTool") == len(rig.jobs()) == len(rig.usage()) == 1
            assert end["execution_state"] == "succeeded" and rig.held() == 0
        assert call(s.owner(), "jobs", body)["execution_id"] == row["execution_id"]


@pytest.mark.parametrize(
    "origin,total,start,end,can_stop",
    [
        ("started", 40, 29, 40, True),
        ("started", 90, 29, 52, True),
        ("intent", 90, 29, 49, True),
        ("intent", 40, 30, 30, True),
        ("started", 40, 29, 40, False),
    ],
)
def test_deadlines_persist(rig, origin, total, start, end, can_stop):
    rig.setup(cancel=can_stop, run_origin=origin)
    limits = dict(queue_ms=30000, run_ms=20000, total_ms=total * 1000)
    with rig.server() as s:
        device = Device(s, s.owner()).connect()
        body = data(device, time_limits=limits)
        row = call(device, "jobs", body, 201)
        assert row["accepted_ms"] == 0
        device.adopt(device.refresh())
        assert call(device, "jobs", body) == row
        rig.run("prepared", step=25000)
        assert rig.jobs()[0]["submitted_at"] == 25000
    set_target(rig.home, time_limits={"queue_ms": 5, "run_ms": 3, "total_ms": 6})
    with rig.server() as s:
        user = s.owner()
        assert call(user, "jobs", body)["time_limits"] == row["time_limits"]
        call(user, "jobs", {**body, "time_limits": {"run_ms": 500}}, 409)
        call(user, "jobs", {**body, "request_id": "new"}, 422)
        for bad in (
            None,
            {},
            [],
            {"hi": 1},
            {"queue_ms": True},
            {"total_ms": 0},
            {"run_ms": 3.2},
            {"run_ms": 2**53},
        ):
            call(user, "jobs", {**body, "request_id": "invalid", "time_limits": bad}, 400)
        rig.t = start * 1000
        rig.run()
        if start == 30:
            assert rig.count("submitTool") == 0 and rig.jobs()[0]["send_phase"] == "not_sent"
            assert rig.rows()[0]["reason_code"] == "expired_before_send"
            assert rig.held() == len(rig.usage()) == 0
        else:
            rig.t = 34000
            rig.begin = 32000
            rig.run()
            [active] = rig.rows()
            assert active["execution_state"] == "running" and active["check_state"] == "known"
            assert active["run_deadline_ms"] == (52000 if origin == "started" else 49000)
            rig.t = end * 1000 - 500
            rig.run()
            assert not rig.count("cancelTool")
            rig.t = end * 1000
            rig.run()
            if can_stop:
                assert rig.jobs()[0]["stop_requested_ms"] == rig.t
                assert (
                    rig.rows()[0]["execution_state"] == "cancelled"
                    and rig.rows()[0]["stop_origin"] == "deadline"
                )
                assert len(rig.usage()) == rig.count("submitTool") == rig.count("cancelTool") == 1
                assert rig.held() == 0
            else:
                assert rig.count("cancelTool") == 0 and rig.held() == 1
                assert rig.rows()[0]["reason_code"] == "deadline_unconfirmed"
                rig.remote = "completed"
                rig.tick()
                assert rig.rows()[0]["execution_state"] == "succeeded"
                assert rig.held() == 0 and len(rig.usage()) == 1
        rig.trace(f"{origin}-{total}-{start}-{end}-{can_stop}")


@pytest.mark.parametrize(
    "gap", ["network", "no_lookup", "old_time", "late_start", "not_started", "status_lost"]
)
def test_deadline_gaps(rig, gap):
    rig.setup(lookup=gap != "no_lookup", run_origin="started")
    with rig.server() as s:
        a = s.owner()
        body = data(a, time_limits={"queue_ms": 30000, "run_ms": 20000, "total_ms": 40000})
        call(a, "jobs", body, 201)
        rig.t = 29000
        if gap in ("network", "no_lookup"):
            rig.timeout = "submitTool"
        if gap == "not_started":
            rig.t = 45000
        rig.run()
        if gap == "not_started":
            assert not rig.jobs() and not rig.usage() and not rig.held()
            assert rig.rows()[0]["reason_code"] == "expired_before_send"
            from test_workspace_page import signed_in

            desktop = signed_in(s, a)
            page = desktop.client.post("/api/v1/workbench", headers=desktop.auth,
                                       json=dict(action="jobs", limit=10, after=0))
            [row] = page.json()["result"]["jobs"]
            [detail] = a.get("symphony/local-issues?account=true")["issues"]
            assert row["execution_id"] == detail["id"]
            assert row["reason_code"] == detail["workspace"]["reason_code"] == "expired_before_send"
            assert not rig.jobs() and not rig.usage() and not rig.held()
            return
        rig.timeout = "statusTool" if gap == "status_lost" else None
        rig.t = 34000 if gap != "old_time" else 20000
        rig.begin = 32000 if gap != "late_start" else 0
        if gap == "old_time":
            assert not rig.run(required=False)
        else:
            rig.run()
        if gap in ("status_lost", "no_lookup", "late_start"):
            assert rig.rows()[0]["check_state"] == "unknown"
        if gap == "network":
            assert rig.rows()[0]["started_ms"] == 32000
            assert rig.count("lookupTool") == 1
        assert rig.held() == 1 and not rig.usage()
    with rig.server():
        rig.t = 41000
        rig.timeout = None
        rig.stop = "timed_out"
        rig.tick(3)
        assert rig.held() == 1 and not rig.usage() and rig.count("submitTool") == 1
        assert rig.count("cancelTool") == int(gap != "no_lookup")
        rig.begin = 32000
        rig.remote = "completed"
        rig.tick(5)
        rig.trace("deadline-" + gap)
        assert rig.held() == int(gap == "no_lookup") and len(rig.usage()) == int(gap != "no_lookup")
        assert rig.count("submitTool") == 1


@pytest.mark.parametrize("gap", ["leased", "prepared", "not_sent", "ack", "responded", "terminal"])
def test_cancel_lost_acceptance(rig, gap):
    with rig.server() as s:
        a = s.owner()
        device = Device(s, a).connect()
        body = data(a)
        receipt = call(a, "jobs", body, 201)
        if gap == "terminal":
            rig.run()
            rig.remote = "completed"
            rig.t = 500
        lease = rig.run("prepared" if gap == "not_sent" else gap)
        row = call(a, "requests/req-1")
        route = "jobs/" + row["execution_id"] + "/actions"
        decision = action(row)
        if gap == "leased":
            assert receipt == row
        else:
            assert rig.held() == 1
        prior = call(a, route, decision)
        assert prior == call(device, route, decision)
        assert prior["decision"] == ("confirmed" if gap == "leased" else "pending")
        assert rig.held() == int(gap != "leased")
        call(a, route, {**decision, "expected_revision": 100}, 409)
        if gap == "not_sent":
            # Old gateway: lost cancel response after not_sent committed.
            with pytest.raises(PowerCut):
                rig.svc.before = lambda name, k: (
                    (_ for _ in ()).throw(PowerCut()) if name == "not_sent" else None
                )
                s.client().portal.call(rig.svc.advance, lease)
    with rig.server() as s:
        rig.tick(4)
        rig.trace("lost-cancel-" + gap)
        [row] = rig.rows()
        assert row["execution_state"] == ("succeeded" if gap == "terminal" else "cancelled")
        assert not rig.held()
        assert rig.count("cancelTool") == int(gap in ("ack", "responded"))
        assert rig.count("submitTool") == len(rig.usage()) == int(gap in ("terminal", "ack", "responded"))
        if gap in ("prepared", "not_sent"):
            assert rig.jobs()[0]["send_phase"] == "not_sent"
        who = s.owner()
        assert call(who, route, decision) == call(who, route + "/op-1")
        assert call(who, route, decision)["decision"] == (
            "already_finished" if gap == "terminal" else "confirmed"
        )


@pytest.mark.parametrize("origin", ["deadline", "user"])
@pytest.mark.parametrize(
    "gap,reply",
    [
        ("stop_intent", "cancelled"),
        ("stop_responded", "cancelled"),
        ("pending", "cancelled"),
        ("pending", "completed"),
        ("pending", "timed_out"),
        ("timeout", "completed"),
    ],
)
def test_mixed_cancel(rig, gap, reply, origin):
    rig.stop = "running"
    with rig.server() as s:
        a = s.owner()
        b = Device(s, a).connect()
        body = data(b, time_limits={"run_ms": 10000})
        row = call(b, "jobs", body, 201)
        route = "jobs/" + row["execution_id"] + "/actions"
        rig.run()
        rig.run(step=500)
        # A stale business snapshot cannot override a later state, but a heartbeat does not invalidate it.
        call(b, route, action(row), 409)
        current = call(a, "requests/req-1")
        assert current["revision"] > row["revision"]
        rig.tick()
        assert current == call(b, "requests/req-1")
        op = action(current)
        if origin == "user":
            pending = call(a, route, op)
            assert pending == call(b, route, op) and pending["decision"] == "pending"
        else:
            rig.t = 10000
        if gap == "timeout":
            rig.timeout = "cancelTool"
        lease = rig.run(gap if gap.startswith("stop_") else "")
        service = rig.svc
        assert rig.held() == 1 and not rig.usage()
        if origin == "deadline":
            call(a, route, op, 409)
        else:
            assert call(b, route, op) == pending
        assert rig.count("cancelTool") == int(gap != "stop_intent")
    with rig.server() as s:
        with pytest.raises(Rejected):
            service.current(lease)
        rig.t = 15000
        rig.timeout = None
        rig.tick()
        who = s.owner()
        prior = list(rig.events)
        for _ in range(3):
            current = call(who, "requests/req-1")
            assert current["stop_origin"] == origin and current["execution_state"] == "running"
            assert current["check_state"] == "unknown" and not current["allowed_actions"]
            assert call(who, "jobs")["jobs"] == [current]
            if origin == "user":
                assert call(who, route, op) == pending
            call(who, route, action(current, op="other"), 409)
        assert rig.events == prior
        rig.remote = reply
        rig.tick(4)
        rig.trace(f"stop-{origin}-{gap}-{reply}")
        [one] = rig.rows()
        [job] = rig.jobs()
        assert one["stop_origin"] == job["stop_origin"] == origin
        assert rig.count("submitTool") == 1 and rig.count("cancelTool") == int(gap != "stop_intent")
        assert len(select(rig.station, "SELECT * FROM station_action")) == 1
        assert rig.held() == int(reply == "timed_out") and len(rig.usage()) == 1 - rig.held()
        assert (
            one["execution_state"]
            == {"cancelled": "cancelled", "completed": "succeeded", "timed_out": "running"}[reply]
        )


@pytest.mark.parametrize("resolution", ["late", "absent", "unknown", "cancel", "close_cut", "late_cancel"])
def test_gap_never_resubmitted(rig, resolution):
    from tcode_agent.maintenance.compute import approve

    rig.remote = "completed"
    with rig.server() as s:
        user = s.owner()
        row = call(user, "jobs", data(user), 201)
        key = row["execution_id"]
        lease = rig.run("handoff")
        old = rig.svc
    with rig.server() as s:
        user = s.owner()
        rig.tick(10, 65000)
        before = list(rig.events)
        for _ in range(3):
            now = call(user, "requests/req-1")
            assert now["execution_state"] == "queued" and now["check_state"] == "unknown"
            assert now["handoff_state"] == "unknown"
        assert not rig.jobs() and rig.held() == 1 and before == rig.events
        with pytest.raises(Rejected):
            old.current(lease)
        if resolution in ("cancel", "late_cancel"):
            assert call(user, "jobs/" + key + "/actions", action(now))["decision"] == "pending"
            assert rig.held() == 1
        ref = json.loads(rig.rows()[0]["downstream_ref"])
        if resolution.startswith("late"):
            # A committed acceptance arrives late. Use an independent clock inside the original window.
            rig.svc.gateway._create(ref, 25)
            # The late receipt arrived after the persisted retry budget was exhausted.
            rig.svc.owner.compute_review = True
            assert approve(rig.svc, key, rig.rows()[0]["revision"], "ops") == "confirmed"
        else:
            review = rig.rows()[0]["revision"]
            with pytest.raises(Rejected):
                approve(rig.svc, key, review, "ops", absence="sha256:" + "0" * 64)
            rig.svc.owner.compute_review = True
            with pytest.raises(Rejected):
                approve(rig.svc, key, review, "ops", absence="wrong")
            if resolution == "unknown":
                rig.trace("gap-hold")
                assert not rig.jobs()
                return
            if resolution == "close_cut":

                def crash(*args):
                    raise PowerCut()

                rig.svc.before = crash
                with pytest.raises(PowerCut):
                    approve(rig.svc, key, review, "ops", absence="sha256:" + "0" * 64)
            else:
                assert approve(rig.svc, key, review, "ops", absence="sha256:" + "0" * 64) == "confirmed"
                assert approve(rig.svc, key, review, "ops", absence="sha256:" + "0" * 64) == "lookup_only"
            assert rig.svc.gateway._create(ref, rig.t)["send_phase"] == "not_sent"
    with rig.server():
        rig.tick(5)
        rig.trace("gap-" + resolution)
        assert len(rig.jobs()) == 1 and rig.count("submitTool") == 0
        assert not rig.held() and not rig.usage()
        assert rig.rows()[0]["execution_state"] == (
            "cancelled" if resolution in ("cancel", "late_cancel") else "failed"
        )


def test_gap_late_delivery_once(rig):
    rig.remote = "completed"
    with rig.server() as s:
        user = s.owner()
        call(user, "jobs", data(user), 201)
        rig.run("handoff")
    with rig.server():
        rig.tick()
        assert not rig.jobs() and rig.held()
        rig.svc.gateway._create(json.loads(rig.rows()[0]["downstream_ref"]), 25)
        rig.tick(5)
        assert rig.count("submitTool") == len(rig.usage()) == 1 and not rig.held()
        rig.trace("late-receipt-before-expiry")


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


def maintenance_env(rig, monkeypatch):
    for k, v in {**rig.cfg, "TCODE_SITE_ORIGIN": rig.site.origin, "TCODE_WORKDIR": str(rig.site.root)}.items():
        monkeypatch.setenv(k, v)


def freeze_and_reopen(rig, monkeypatch, *, verify=None):
    from tcode_agent.maintenance.__main__ import _chat_probe
    from tcode_agent.maintenance.guard import Control
    from tcode_agent.maintenance.snapshot import capture, inspect_snapshot, restore_copy

    maintenance_env(rig, monkeypatch)
    candidate = rig.home / "candidate"
    with Control(rig.site.root).hold() as owner:
        frozen = capture(owner, freeze=True)
        report = inspect_snapshot(owner, frozen)
        assert not report["issues"], report
        assert owner.state["mode"] == "R0"
        restore_copy(owner, candidate, frozen)
        if verify:
            verify(owner, candidate / "data", report)
        _chat_probe(owner, candidate, "reviewer")
        assert owner.scope["profile"] == "chat"
        print("P4_FREEZE", json.dumps(dict(snapshot=frozen, counts=report["counts"], issues=report["issues"])))
        return frozen


def review(rig, cmd, **kwargs):
    from tcode_agent.maintenance.compute import main

    args = [cmd, "--entry", "direct", "--workdir", str(rig.site.root), "--reviewer", "reviewer"]
    for k, v in kwargs.items():
        args.extend(["--" + k, str(v)])
    return main(args)


@pytest.mark.parametrize("limit", [1, 2])
def test_probe_reuses_real_limit(rig, monkeypatch, limit):
    rig.cfg = config(rig.home, queue=limit, per_user=limit)
    with rig.server() as s:
        user = s.owner()
        call(user, "jobs", data(user, "old"), 201)
        call(user, "jobs", data(user, "probe-unapproved"), 403)
    snap = freeze_and_reopen(rig, monkeypatch)
    args = dict(snapshot=snap, tenant=user.tid, user=user.uid, target="numbers")
    rig.remote = "completed"
    assert review(rig, "probe", **args) == (2 if limit == 1 else 0)
    assert review(rig, "probe", **args) == (2 if limit == 1 else 0)
    assert rig.held() == 1 and len(rig.rows()) == limit
    assert rig.count("submitTool") == len(rig.usage()) == limit - 1
    with rig.server() as s:
        if limit == 1:
            assert not rig.svc
        else:
            assert rig.svc and not rig.svc.claim()
            assert call(s.owner(), "requests/old")["handoff_state"] == "unknown"
        rig.trace("capacity-" + str(limit))


def test_recovery_s0_coexistence_real_publication(rig, monkeypatch):
    """E73. A/B before S0. Q1-Q4 after S0, with an autonomous real file target for Q3/Q4."""
    import time

    from test_compute import file_config, file_relay, published, service, wait

    from tcode_agent.maintenance.guard import Control
    from tcode_agent.maintenance.snapshot import capture, verified

    with file_relay() as relay, service(rig.home, relay) as (port, worker):
        rig.real_files = True
        rig.t = int(time.time() * 1000)
        rig.remote = "completed"
        config(rig.home, queue=12, per_user=10, parallel=6, user_parallel=5)
        rig.setup()
        manifest = json.loads(rig.path.read_bytes())
        rig.cfg = file_config(rig.home, relay, port)
        manifest["targets"].extend(json.loads(rig.path.read_bytes())["targets"])
        rig.path.write_text(json.dumps(manifest))
        bodies, keys = {}, {}

        def create(user, name, *, files=False):
            body = filedata(user, name, 0) if files else data(user, name)
            bodies[name] = body
            keys[name] = call(user, "jobs", body, 201)["execution_id"]

        with rig.server() as s:
            user = s.owner()
            create(user, "A")
            create(user, "B")
        maintenance_env(rig, monkeypatch)
        with Control(s.root).hold() as owner:
            base = capture(owner, freeze=False)
            initial, _ = verified(owner, base)
            original = initial / "data" / storage.STATION
        with rig.server() as s:
            relay.client = s.client()
            actor = s.owner()
            other = Device(s, actor).connect()
            create(actor, "Q1")
            create(actor, "Q2")
            rig.run("responded", only=keys["Q2"])
            assert rig.rows()[3]["remote_id"] is None
            create(other, "Q4", files=True)
            rig.run(only=keys["Q4"])
            wait(lambda: select(worker, "SELECT 1 FROM jobs WHERE status='completed'"))
            # The public file worker uses wall time. Never interpret a real
            # computation stamped later than our fake clock as a completed one.
            rig.t = max(rig.t + 550, int(time.time() * 1000))
            rig.run(only=keys["Q4"])
            assert published(s, keys["Q4"])
            rig.t = int(time.time() * 1000)
            relay.block = "part"
            create(other, "Q3", files=True)
            rig.run(only=keys["Q3"])
            wait(lambda: select(worker, "SELECT 1 FROM jobs WHERE status='publishing'"))
            # The public file worker uses wall time. Never interpret a real
            # computation stamped later than our fake clock as a completed one.
            rig.t = max(rig.t + 550, int(time.time() * 1000))
            rig.run(only=keys["Q3"])
            assert not published(s, keys["Q3"])
            assert len(rig.usage()) == 2 and rig.held() == 4
            relay.client = None
        # Old acceptance file with current gateway, file space and independent guard.
        saved = rig.home / "latest"
        rig.station.rename(saved)
        shutil.copy2(original, rig.station)
        assert [r["request_id"] for r in rig.rows()] == ["A", "B"]
        with rig.server() as s:
            assert not rig.svc
            call(s.owner(), "jobs", bodies["Q1"], 503)
            assert len(rig.jobs()) == 3 and len(rig.sent) == 1
        rig.station.unlink()
        saved.rename(rig.station)

        def inspect(owner, root, report):
            assert report["counts"]["held_jobs"] == 4
            assert report["counts"]["accepted_jobs"] == 6
            assert report["counts"]["gateway_jobs"] == 3
            assert len(select(root / storage.STATION, "SELECT * FROM station_usage")) == 2

        snap = freeze_and_reopen(rig, monkeypatch, verify=inspect)
        with rig.server():
            assert rig.svc is None
        args = dict(snapshot=snap, tenant=actor.tid, user=actor.uid, target="numbers")
        assert review(rig, "probe", **args) == 0
        rig.t = int(time.time() * 1000) + 16000
        with rig.server() as s:
            assert not rig.svc.claim()
            user = s.owner()
            d = Device(s, user).connect()
            for name, body in bodies.items():
                reply = call(d, "requests/" + name)
                assert reply == call(user, "jobs", body) and reply["execution_id"] == keys[name]
            assert len(rig.sent) == 2 and len(rig.usage()) == 3

        def allow(name):
            row = next(r for r in rig.rows() if r["execution_id"] == keys[name])
            params = dict(revision=row["revision"], execution=keys[name])
            assert review(rig, "release", **params) == 0
            assert review(rig, "release", **params) == 0

        allow("A")
        with rig.server():
            rig.tick(3)
            assert rig.rows()[0]["execution_state"] == "succeeded" and len(rig.sent) == 3
            assert all(r["downstream_ref"] is None for r in rig.rows()[1:3])
        allow("Q1")
        allow("Q2")
        with rig.server():
            rig.tick(6)
            assert len(rig.sent) == 4 and rig.count("lookupTool") == 1
            assert rig.rows()[1]["downstream_ref"] is None
            assert rig.rows()[2]["execution_state"] == rig.rows()[3]["execution_state"] == "succeeded"
            assert not published(s, keys["Q3"])
        allow("Q3")
        with rig.server() as s:
            relay.client = s.client()
            relay.block = None
            wait(lambda: len(select(worker, "SELECT 1 FROM jobs WHERE status='completed'")) == 2)
            rig.tick(3)
            assert published(s, keys["Q3"])
            assert rig.held() == 1 and len(rig.usage()) == 6
            assert select(worker, "SELECT executions FROM activity") == [{"executions": 1}] * 2
            assert sum(t[0] == "seal" for t in relay.traffic) == 2
            assert len(rig.sent) == 4 and len(rig.jobs()) == 6
            rig.trace("E73-recovered")
            print(
                "P4_E73",
                json.dumps(
                    dict(
                        original=base,
                        latest=snap,
                        keys=keys,
                        usage=rig.usage(),
                        worker=select(worker, "SELECT * FROM activity"),
                        seals=2,
                    )
                ),
            )


@pytest.mark.parametrize(
    "condition",
    [
        "concurrent",
        "gap",
        "terminal",
        "change",
        "attempt",
        "handler",
        "withdrawal",
        "mixed",
        "input",
        "backwards",
        "unsupported",
    ],
)
def test_session_cancel_through_original_route(rig, condition):
    import concurrent.futures

    from test_site_workflows import prepare, signed

    from tcode_agent.protocol.compute import ROOT
    from tcode_agent.runtime import task_runtime_db as index
    from tcode_agent.runtime.task_runtime import (
        TaskRuntimeStore,
        task_runtime_id_for_external_job,
    )

    if condition == "unsupported":
        rig.setup(cancel=False)
    with rig.server() as s:
        user = s.owner()
        other = s.owner()
        workspace = prepare(s, user)
        body = data(user)
        initial = user.client.post(
            ROOT + "/jobs", json=body, headers={**user.headers, "x-tcode-session": "one"}
        )
        assert initial.status_code == 201 and not initial.json().get("link_pending"), initial.text
        key = initial.json()["execution_id"]
        rig.run()
        rig.tick()
        runtime_id = task_runtime_id_for_external_job(key)
        path = "runtime/jobs/" + key
        detail = path + "?session_id=one&workspace_id=demo"
        before = user.get(detail)["job"]
        assert before["cursor"] == 1 and before["status"] == "running"
        assert before["cancellation_supported"] == (condition != "unsupported")

        def event(phase="heartbeat", status="queued", kind="mcp_job", **kw):
            with signed(user):
                TaskRuntimeStore.record_event(
                    runtime_id=runtime_id,
                    session_id="one",
                    runtime_kind=kind,
                    phase=phase,
                    status=status,
                    metadata=kw,
                    workdir=str(workspace),
                )

        event(heartbeat=10)
        assert other.get(detail)["job"]["cursor"] == 2
        event("lease_renewed", lease_until=60)
        event("log", message="example")
        current = user.get(detail)["job"]
        assert current["cursor"] == 4 and current["revision"] == before["revision"]
        payload = dict(
            session_id="one",
            workspace_id="demo",
            expected_cursor=1,
            operation_id="cancel-1",
            expected_revision=before["revision"],
            attempt=before["attempt"],
        )
        expected = 409
        if condition == "gap":
            with signed(user), index.connection(str(workspace), write=True) as (db, scope):
                db.execute(
                    "DELETE FROM task_runtime_events WHERE scope_id=? AND runtime_id=? AND seq=2",
                    (scope, runtime_id),
                )
            assert not user.get(detail)["job"]["cancellation_supported"]
        elif condition == "terminal":
            rig.remote = "completed"
            rig.tick()
        elif condition == "attempt":
            event(attempt=2)
        elif condition == "change":
            event("unrecognized")
        elif condition == "handler":
            event(kind="unknown")
            expected = 404
        elif condition == "input":
            event(inputs=["changed"])
        elif condition == "backwards":
            payload["expected_cursor"] = 5
        elif condition == "withdrawal":
            set_target(rig.home, members={})
            user.get(detail, status=404)
            user.get(path + "/events?session_id=one&workspace_id=demo", status=404)
            expected = 404
        elif condition == "mixed":
            decision = call(user, "jobs/" + key + "/actions", action(call(user, "requests/req-1")))
            assert decision["decision"] == "pending"
        if condition == "concurrent":
            with concurrent.futures.ThreadPoolExecutor(2) as pool:
                replies = list(pool.map(lambda who: who.call(path + "/cancel", **payload), (user, other)))
            assert all(
                r["job"]["phase"] == "cancel_pending" and r["job"]["status"] == "running" for r in replies
            )
            assert not rig.count("cancelTool")
            user.call(path + "/cancel", status=409, **{**payload, "expected_cursor": 3})
            rig.tick()
            assert other.call(path + "/cancel", **payload)["job"]["status"] == "cancelled"
            assert not user.get(detail)["job"]["cancellation_supported"]
            assert (
                rig.count("cancelTool") == 1 and len(select(rig.station, "SELECT * FROM station_action")) == 1
            )
            print(
                "P4_SESSION",
                json.dumps(
                    dict(
                        cursor=[1, 2, 4],
                        before=before["revision"],
                        after=current["revision"],
                        results=[x["job"]["phase"] for x in replies],
                        stops=rig.count("cancelTool"),
                    )
                ),
            )
        else:
            user.call(path + "/cancel", status=expected, **payload)
            assert rig.count("cancelTool") == 0
            assert len(select(rig.station, "SELECT * FROM station_action")) == int(condition == "mixed")


def records_digest(path):
    import hashlib
    from contextlib import closing

    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        tables = [r[0] for r in db.execute('SELECT name FROM sqlite_schema WHERE type="table"')]
        return {
            t: hashlib.sha256(repr(db.execute('SELECT * FROM "' + t + '"').fetchall()).encode()).hexdigest()
            for t in tables
        }


def test_board_uses_owned_session_job_without_side_effects(rig):
    from test_site_workflows import prepare
    from tcode_agent.protocol.compute import ROOT

    with rig.server() as s:
        owner = s.owner()
        owner.create("other@example.test")
        other = s.web("other@example.test")
        prepare(s, owner)
        raw = owner.client.post(ROOT + "/jobs", json=data(owner),
                                headers={**owner.headers, "x-tcode-session": "one"})
        assert raw.status_code == 201
        job = raw.json()["execution_id"]
        board = "symphony/local-issues"
        filters = "?workspace_id=demo&filter_session_ids=one"
        assert not other.get(board)["issues"]
        assert not owner.get(board + "?workspace_id=another")["issues"]
        assert not owner.get(board + "?filter_session_ids=two")["issues"]
        assert not owner.get(board + "?q=unrelated")["issues"]
        assert owner.get(board + "?q=" + job)["issues"][0]["id"] == job
        before = [records_digest(p) for p in (rig.station, rig.gateway)]
        for _ in range(3):
            [row] = owner.get(board + filters)["issues"]
            assert row["state"] == "queued"
            workspace = row["workspace"]
            assert workspace["job_ref"] == dict(broker="tcode-site", job_id=job)
            assert workspace["session_id"] == "one" and workspace["workspace_id"] == "demo"
            assert "workdir" not in workspace
            assert workspace["handoff"]["execution_id"] == job
        assert not rig.sent and before == [records_digest(p) for p in (rig.station, rig.gateway)]
        rig.run()
        rig.tick()
        [active] = owner.get(board + filters)["issues"]
        assert active["state"] == "running"
        assert rig.count("submitTool") == 1
        runtime = "runtime/jobs/" + job
        detail = owner.get(runtime + "?workspace_id=demo&session_id=one")["job"]
        assert detail["cancellation_supported"] and detail["external_id"] == job
        history = detail["metadata"]["site_timeline"]
        assert history[0]["kind"] == "queued" and history[-1]["kind"] == "running"
        assert all(set(entry) == {"kind", "at"} for entry in history)
        assert detail["cursor"] == 1 < detail["revision"]
        decision = dict(workspace_id="demo", session_id="one", expected_cursor=detail["cursor"],
                        attempt=detail["attempt"], expected_revision=detail["revision"], operation_id="from-board")
        other.call(runtime + "/cancel", status=404, **decision)
        owner.call(runtime + "/cancel", **decision)
        [stopping] = owner.get(board + filters)["issues"]
        assert stopping["workspace"]["cancellation"]["state"] == "pending"
        rig.run()
        rig.tick()
        [ended] = owner.get(board + filters)["issues"]
        assert ended["state"] == "cancelled" and "handoff" not in ended["workspace"]
        timeline = owner.get(runtime + "?workspace_id=demo&session_id=one")["job"]["metadata"]["site_timeline"]
        assert [step["kind"] for step in timeline][-2:] == ["cancel_pending", "cancelled"]
        assert rig.count("submitTool") == 1
        set_target(rig.home, members={})
        assert not owner.get(board)["issues"]


def submit_session_job(owner, request_id, sid="one"):
    from tcode_agent.protocol.compute import ROOT

    response = owner.client.post(ROOT + "/jobs", json=data(owner, request_id),
                                 headers={**owner.headers, "x-tcode-session": sid})
    assert response.status_code in (200, 201), response.text
    return response.json()["execution_id"]


def test_board_projection_releases_receipt_lock_before_result_io(rig, monkeypatch):
    from contextlib import closing
    from test_site_workflows import prepare

    with rig.server() as s:
        owner = s.owner()
        prepare(s, owner)
        key = submit_session_job(owner, "page-read")
        rig.run()
        rig.tick()
        rig.remote = "completed"
        rig.run(step=1000, only=key)
        before = records_digest(rig.station)
        calls = []
        original = rig.svc.view

        def project(row, *args, **kwargs):
            # Result resolution can read a different database. A writer must
            # be able to commit to the receipt database throughout this step.
            with closing(sqlite3.connect(rig.station, timeout=0)) as probe:
                probe.execute("BEGIN EXCLUSIVE")
                probe.rollback()
            calls.append((row["execution_id"], kwargs.get("summary", False)))
            return original(row, *args, **kwargs)

        monkeypatch.setattr(rig.svc, "view", project)
        board = "symphony/local-issues"
        for query in ("?account=true", "?workspace_id=demo&receipt_session_id=one&q=" + key):
            [row] = owner.get(board + query)["issues"]
            assert row["id"] == key and row["state"] == "completed"
        assert call(owner, "jobs/" + key)["execution_id"] == key
        assert calls == [(key, False)] * 3
        calls.clear()
        assert owner.get(board + "?activity=true&workspace_id=demo")["issues"] == [
            {"id": key, "state": "completed"}
        ]
        assert calls == [(key, True)]
        calls.clear()
        job = owner.get(f"runtime/jobs/{key}?session_id=one&workspace_id=demo")["job"]
        assert job["metadata"]["site_timeline"] and calls and set(calls) == {(key, True)}
        assert before == records_digest(rig.station) and rig.count("submitTool") == 1


def test_activity_stays_scoped_keeps_live_handoffs_and_rechecks_access(rig):
    from test_site_workflows import prepare

    with rig.server() as s:
        owner = s.owner()
        owner.create("other@example.test")
        other = s.web("other@example.test")
        prepare(s, owner)
        job = submit_session_job(owner, "activity-read")
        board = "symphony/local-issues?activity=true"
        scope = board + "&filter_session_ids=one"
        before = records_digest(rig.station)
        for suffix in ("", "&account=true", "&workspace_id=demo&q=" + job,
                       "&workspace_id=demo&receipt_session_id=one"):
            assert owner.client.get("/api/" + board + suffix, headers=owner.headers).status_code == 400
        assert not other.get(scope)["issues"]
        assert not owner.get(scope + "&workspace_id=another")["issues"]
        assert not owner.get(board + "&filter_session_ids=two")["issues"]
        [row] = owner.get(scope)["issues"]
        assert row["state"] == "queued" and row["id"] == job
        assert row["workspace"]["handoff"]["execution_id"] == job
        assert not rig.sent and before == records_digest(rig.station)
        set_target(rig.home, members={})
        assert not owner.get(scope)["issues"]


def test_dispatch_keeps_receipt_commits_off_the_web_loop(rig, monkeypatch):
    import threading

    rig.remote = "completed"
    with rig.server() as s:
        owner = s.owner()
        call(owner, "jobs", data(owner), 201)
        loop = s.client().portal.call(threading.get_ident)
        commits = []
        original = storage.Store._confirm

        def record(store, entry):
            commits.append((store.side, entry["kind"], threading.get_ident() == loop))
            return original(store, entry)

        monkeypatch.setattr(storage.Store, "_confirm", record)
        rig.run()
        rig.run(step=1000)
        assert rig.count("submitTool") == 1 and rig.rows()[0]["execution_state"] == "succeeded"
        assert {side for side, _, _ in commits} == {"station", "gateway"}
        assert not [item for item in commits if item[2]]


def test_shutdown_during_durable_intent_does_not_send_or_reissue(rig, monkeypatch):
    import threading

    with rig.server() as s:
        owner = s.owner()
        call(owner, "jobs", data(owner), 201)
        svc = rig.svc
        lease = svc.claim()
        update = svc.gateway.update
        release = threading.Event()

        async def interrupt():
            loop = asyncio.get_running_loop()
            entered = asyncio.Event()

            def slow(job, **changes):
                result = update(job, **changes)
                if changes.get("send_phase") == "intent":
                    loop.call_soon_threadsafe(entered.set)
                    assert release.wait(5)
                return result

            monkeypatch.setattr(svc.gateway, "update", slow)
            task = asyncio.create_task(svc.work(lease))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                task.cancel()
                await asyncio.sleep(0)
                assert not task.done()
            finally:
                release.set()
                await asyncio.gather(task, return_exceptions=True)
            assert task.cancelled()

        s.client().portal.call(interrupt)
        assert not rig.sent and rig.jobs()[0]["send_phase"] == "intent"
    with rig.server():
        rig.tick(2)
        assert not rig.sent and rig.count("lookupTool") >= 1
        assert rig.held() == 1 and rig.rows()[0]["check_state"] == "unknown"


def test_confirmed_running_after_cancel_does_not_consume_unknown_retries(rig):
    limits = dict(queue_ms=30000, run_ms=120000, total_ms=160000)
    rig.setup(time_limits=limits)
    rig.stop = "running"
    with rig.server() as s:
        owner = s.owner()
        key = call(owner, "jobs", data(owner, time_limits=limits), 201)["execution_id"]
        rig.run()
        rig.run(step=500)
        original = rig.rows()[0]["run_deadline_ms"]
        route = "jobs/" + key + "/actions"
        op = action(call(owner, "requests/req-1"))
        assert call(owner, route, op)["decision"] == "pending"
        rig.run()
        for _ in range(12):
            rig.run(step=5000)
            [row] = rig.rows()
            assert row["reason_code"] == "cancel_pending" and row["check_state"] == "unknown"
            assert row["retries"] == 0 and row["next_ms"] is not None
            assert row["run_deadline_ms"] == original and rig.held() == 1
        rig.remote = "completed"
        rig.run(step=5000)
        assert rig.rows()[0]["execution_state"] == "succeeded"
        assert rig.count("submitTool") == rig.count("cancelTool") == 1
        assert rig.held() == 0 and len(rig.usage()) == 1


@pytest.mark.parametrize("cause", ["deadline", "no_status"])
def test_cancel_loses_proof_or_expires_still_stops_automatically(rig, cause):
    from tcode_agent.server.compute.dispatch import RETRY_LIMIT

    rig.stop = "running"
    with rig.server() as s:
        owner = s.owner()
        key = call(owner, "jobs", data(owner), 201)["execution_id"]
        rig.run()
        rig.run(step=500)
        now = call(owner, "requests/req-1")
        call(owner, "jobs/" + key + "/actions", action(now))
        rig.run()
        if cause == "no_status":
            rig.remote = "unknown"
        else:
            rig.t = rig.rows()[0]["run_deadline_ms"]
        for i in range(RETRY_LIMIT):
            rig.t = max(rig.t, rig.rows()[0]["next_ms"])
            rig.run()
            assert rig.rows()[0]["retries"] == i + 1
        assert not rig.run(step=90000, required=False)
        assert rig.count("submitTool") == rig.count("cancelTool") == 1
        assert rig.held() == 1 and not rig.usage()


def test_long_running_task_coalesces_tracking_writes_but_cancel_wakes_immediately(rig):
    limits = dict(queue_ms=30000, run_ms=120000, total_ms=160000)
    rig.setup(time_limits=limits)
    with rig.server() as s:
        owner = s.owner()
        key = call(owner, "jobs", data(owner, time_limits=limits), 201)["execution_id"]
        rig.run()
        rig.run(step=500)
        rig.t = 60000
        rig.run()
        stable = rig.rows()[0]
        assert stable["next_ms"] == rig.t + 2000
        assert not rig.run(step=1200, required=False)
        now = call(owner, "requests/req-1")
        assert call(owner, "jobs/" + key + "/actions", action(now))["decision"] == "pending"
        assert rig.rows()[0]["next_ms"] == rig.t
        rig.run()
        assert rig.count("submitTool") == rig.count("cancelTool") == 1
        assert rig.rows()[0]["run_deadline_ms"] == stable["run_deadline_ms"]


def test_tracking_writes_less_often_without_moving_deadlines(rig):
    with rig.server() as s:
        owner = s.owner()
        limits = dict(queue_ms=30000, run_ms=20000, total_ms=40000)
        call(owner, "jobs", data(owner, time_limits=limits), 201)
        rig.run()
        rig.run(step=500)
        rig.run(step=500)
        fast = rig.rows()[0]
        assert fast["next_ms"] == rig.t + 300
        rig.t = 16000
        rig.run()
        stable = rig.rows()[0]
        assert stable["next_ms"] == rig.t + 1000
        assert not rig.run(step=500, required=False)
        rig.t = 19500
        rig.run()
        near = rig.rows()[0]
        assert near["next_ms"] == rig.t + 300
        assert near["run_deadline_ms"] == stable["run_deadline_ms"] == fast["run_deadline_ms"] == 20000
        assert rig.count("submitTool") == 1 and not rig.count("cancelTool")


@pytest.mark.parametrize("route", ["receipt", "board", "events", "runtime"])
def test_publishing_receipt_stays_visible_during_a_slow_checkpoint(rig, monkeypatch, route):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    import time

    from test_site_workflows import prepare

    with rig.server() as s:
        owner = s.owner()
        prepare(s, owner)
        key = submit_session_job(owner, "in-flight")
        store = rig.svc.store
        confirm = store._confirm
        entered = threading.Event()

        def slow(entry):
            assert entry["kind"] == "dispatch"
            entered.set()
            time.sleep(.25)
            confirm(entry)

        monkeypatch.setattr(store, "_confirm", slow)
        with ThreadPoolExecutor(1) as pool:
            phase = pool.submit(rig.run, "handoff")
            assert entered.wait(4)
            if route == "receipt":
                assert call(owner, "requests/in-flight")["execution_id"] == key
            elif route == "board":
                assert [issue["id"] for issue in owner.get("symphony/local-issues")["issues"]] == [key]
            elif route == "runtime":
                job = owner.get(f"runtime/jobs/{key}?session_id=one&workspace_id=demo")["job"]
                assert job["external_id"] == key and job["metadata"]["site_timeline"]
            else:
                assert call(owner, f"jobs/{key}/events")["event_cursor"] == 1
            phase.result()
        assert not rig.sent and rig.held() == 1


@pytest.mark.parametrize("side", ["station", "gateway"])
def test_worker_observes_live_file_receipt_without_resubmitting(rig, monkeypatch, side):
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    from tcode_agent.server.compute import worker

    rig.cfg = config(rig.home, files=True)
    set_target(rig.home, token_env="TCODE_COMPUTE_DEMO")
    with rig.server(TCODE_SITE_FILES="lab", TCODE_COMPUTE_DEMO="isolated-test-secret") as s:
        owner = s.owner()
        key = call(owner, "jobs", filedata(owner), 201)["execution_id"]
        rig.run()
        row, grant, _, job = worker._confirmed(key)
        assert job["send_phase"] == "ack" and grant
        store, receipt = ((rig.svc.store, key) if side == "station"
                          else (rig.svc.gateway.store, job["job_id"]))
        entered = threading.Event()
        confirm = store._confirm

        def slow(entry):
            entered.set()
            time.sleep(.25)
            confirm(entry)

        def checkpoint():
            with store.change(receipt):
                pass

        monkeypatch.setattr(store, "_confirm", slow)
        with ThreadPoolExecutor(1) as pool:
            committing = pool.submit(checkpoint)
            assert entered.wait(4)
            fresh, current, _, remote = worker._confirmed(key)
            committing.result()
        assert current == grant and row["authority_ref"] == fresh["authority_ref"]
        assert remote == job and rig.count("submitTool") == 1


@pytest.mark.parametrize("outcome", ["commit", "replace", "timeout", "interrupted"])
def test_worker_wait_releases_file_writer_and_rechecks_grant(rig, monkeypatch, outcome):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace

    from test_site_files import operation
    from tcode_agent.server.compute import worker

    rig.cfg = config(rig.home, files=True)
    set_target(rig.home, token_env="TCODE_COMPUTE_DEMO")
    with rig.server(TCODE_SITE_FILES="lab", TCODE_COMPUTE_DEMO="isolated-test-secret") as s:
        owner = s.owner()
        key = call(owner, "jobs", filedata(owner), 201)["execution_id"]
        rig.run()
        row, grant, _, _ = worker._confirmed(key)
        access = worker.file_access(worker.ownership(row), expected=grant)
        token = worker.invoke(access, "rotate", id=grant["id"])["credential"]
        sender = SimpleNamespace(client=s.client(), headers={"X-Artifact-Token": token})
        binding = operation(sender, "open")["binding"]
        store = rig.svc.store
        confirm = store._confirm
        entered, waiting, release = (threading.Event() for _ in range(3))
        operations = []
        sdk_access = type(access)
        run = sdk_access._run

        def count(self, db, action, body, chunk):
            if action == "revoke":
                operations.append(action)
            return run(self, db, action, body, chunk)

        def slow(entry):
            event = store._publishing[entry["checkpoint"]]
            wait = event.wait

            def notified(timeout):
                waiting.set()
                return wait(timeout)

            monkeypatch.setattr(event, "wait", notified)
            entered.set()
            assert release.wait(5)
            if outcome != "interrupted":
                confirm(entry)

        def checkpoint():
            with store.change(key):
                pass

        monkeypatch.setattr(sdk_access, "_run", count)
        monkeypatch.setattr(store, "_confirm", slow)
        expected = {"commit": 200, "replace": 403, "timeout": 503, "interrupted": 503}[outcome]
        with ThreadPoolExecutor(2) as pool:
            committing = pool.submit(checkpoint)
            try:
                assert entered.wait(3)
                request = pool.submit(operation, sender, "revoke", expected, binding=binding)
                assert waiting.wait(3)
                # Acquiring the same file writer would fail if the caller
                # waited inside the SDK's initial BEGIN IMMEDIATE.
                with closing(sqlite3.connect(access.store.db, timeout=.1)) as db:
                    db.execute("BEGIN IMMEDIATE")
                if outcome == "replace":
                    worker.invoke(access, "rotate", id=grant["id"])
                if outcome == "timeout":
                    request.result(3)
            finally:
                release.set()
            committing.result()
            request.result()
        assert operations == (["revoke"] if outcome == "commit" else [])
        assert not store._publishing and rig.count("submitTool") == 1


def test_pending_checkpoint_does_not_block_another_request_or_owner(rig, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading

    with rig.server() as s:
        owner = s.owner()
        owner.create("peer@example.test")
        peer = s.web("peer@example.test")
        first = call(owner, "jobs", data(owner, "first"), 201)
        second = call(owner, "jobs", data(owner, "second"), 201)
        entered, finish = threading.Event(), threading.Event()
        confirm = rig.svc.store._confirm

        def slow(entry):
            entered.set()
            assert finish.wait(5)
            confirm(entry)

        monkeypatch.setattr(rig.svc.store, "_confirm", slow)
        monkeypatch.setattr(storage, "BOARD_BUSY_MS", 400)
        with ThreadPoolExecutor(1) as pool:
            phase = pool.submit(rig.run, "handoff", only=first["execution_id"])
            try:
                assert entered.wait(3)
                assert not call(peer, "jobs")["jobs"]
                assert call(owner, "requests/second") == second
                call(owner, "jobs/" + first["execution_id"], status=503)
            finally:
                finish.set()
            phase.result()
        assert len(call(owner, "jobs")["jobs"]) == 2 and not rig.sent


def test_two_clients_cancelling_while_the_same_decision_is_being_saved(rig, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    import time

    with rig.server() as s:
        owner = s.owner()
        device = Device(s, owner).connect()
        row = call(device, "jobs", data(device), 201)
        route = f"jobs/{row['execution_id']}/actions"
        op = action(row)
        entered = threading.Event()
        change = rig.svc.store.change

        @contextmanager
        def slow(*args, **kwargs):
            if not entered.is_set():
                entered.set()
                time.sleep(.25)
            with change(*args, **kwargs) as db:
                yield db

        monkeypatch.setattr(rig.svc.store, "change", slow)
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(call, owner, route, op)
            assert entered.wait(4)
            second = pool.submit(call, device, route, op)
            assert first.result() == second.result()
        assert len(select(rig.station, "SELECT * FROM station_action")) == 1
        assert not rig.sent and not rig.held()


def test_board_busy_is_temporary_without_progress_or_empty_success(rig, monkeypatch):
    from contextlib import closing
    from test_site_workflows import prepare

    with rig.server() as s:
        owner = s.owner()
        prepare(s, owner)
        key = submit_session_job(owner, "page-busy")
        before = records_digest(rig.station)
        board = "symphony/local-issues?workspace_id=demo"
        # Shorten only the read wait. Use a real writer competing with the ASGI request.
        monkeypatch.setattr(storage, "BOARD_BUSY_MS", 30)
        with closing(sqlite3.connect(rig.station)) as writer:
            writer.execute("BEGIN EXCLUSIVE")
            assert owner.get(board, status=503)["detail"] == "无法读取当前账号的任务"
            writer.rollback()
        [row] = owner.get(board)["issues"]
        assert row["id"] == key and row["state"] == "queued"
        assert before == records_digest(rig.station) and not rig.sent


def test_account_overview_is_paged_read_only_and_uses_station_authority(rig):
    from test_site_workflows import prepare
    from test_workspace_page import signed_in
    from tcode_agent.protocol.compute import receipt_key

    with rig.server() as s:
        owner = s.owner()
        owner.create("peer@example.test")
        peer = s.web("peer@example.test")
        prepare(s, owner)
        d, other = signed_in(s, owner), signed_in(s, peer)
        first = submit_session_job(owner, "site-first")
        native = call(d, "jobs", data(d, "desktop-second"), 201)
        second = native["execution_id"]
        board = "symphony/local-issues"

        def page(who=d, after=0, limit=1, status=200):
            r = who.client.post("/api/v1/workbench", headers=who.auth,
                                json=dict(action="jobs", limit=limit, after=after))
            assert r.status_code == status, r.text[:200]
            if status == 200:
                return r.json()["result"]

        before = [records_digest(p) for p in (rig.station, rig.gateway)]
        result = page()
        [row] = result["jobs"]
        assert row["execution_id"] == second and row["source"] == "desktop" and row["session"] is None
        proof = row["handoff"]
        assert proof["execution_id"] == second and proof["revision"] == row["revision"]
        assert proof["instance_id"] == native["instance_id"] and proof["attempt"] == row["attempt"]
        assert proof["time_limits"]["total_deadline_ms"] == native["time_limits"]["total_deadline_ms"]
        assert proof["request_key"].startswith("sha256:") and "request_id" not in proof
        assert row["receipt"] == receipt_key(*(native[k] for k in (
            "request_id", "request_digest", "origin_ref", "target_id", "target_version", "contract_digest")))
        assert not set(row).intersection({"request_id", "origin_ref", "target_server", "result", "artifact", "parameters"})
        last = page(after=result["next"])
        [job] = last["jobs"]
        assert job["execution_id"] == first and last["next"] is None
        assert job["session"]["session_id"] == "one" and "receipt" not in job
        assert page(other) == dict(jobs=[], next=None)
        page(limit=101, status=422)
        page(after=-1, status=422)
        assert [x["id"] for x in owner.get(board)["issues"]] == [first]
        all_jobs = owner.get(board + "?account=true&limit=1")
        [external] = all_jobs["issues"]
        assert external["id"] == second and external["workspace"]["site_execution"]
        assert not external["workspace"]["session_id"]
        assert owner.get(board + "?account=true&after=" + str(all_jobs["next"]))["issues"][0]["id"] == first
        assert owner.get(board + "?account=true&filter_session_ids=one")["issues"][0]["id"] == first
        assert not peer.get(board + "?account=true")["issues"]
        assert not rig.sent and before == [records_digest(p) for p in (rig.station, rig.gateway)]
        set_target(rig.home, members={})
        assert page()["jobs"] == []


def test_result_session_only_on_explicit_current_owned_version(rig):
    from test_site_workflows import prepare
    from test_workbench import desktop, do

    with rig.server() as s:
        owner = s.owner()
        owner.create("peer@example.test")
        peer = s.web("peer@example.test")
        prepare(s, owner)
        prepare(s, peer, sid="peer-one")
        d = desktop(s, owner)
        def sessions():
            return {r["session_id"] for p in do(d) for r in p["sessions"]}
        before = sessions()
        execution = submit_session_job(owner, "share-result")
        cmd = dict(action="from_result", operation_id="open-1", workspace_id="demo",
                   generation=1, execution_id=execution, revision=call(owner, "jobs/" + execution)["revision"])
        do(d, 409, **cmd)
        rig.remote = "completed"
        rig.run()
        rig.tick()
        job = call(owner, "jobs/" + execution)
        assert job["result"] and job["revision"] > cmd["revision"]
        do(d, 409, **cmd)
        assert sessions() == before
        cmd["revision"] = job["revision"]
        do(desktop(s, peer), 404, **cmd)
        do(d, 422, **cmd, attachment={"ref": "fake"})
        created = do(d, **cmd)
        assert created["session_id"] != "one" and created["attachment"]["result"] == job["result"]
        assert do(d, **cmd)["session_id"] == created["session_id"]
        assert sessions() == before | {created["session_id"]} and rig.count("submitTool") == 1
        assert not created["running"]


def test_selected_completed_board_job_has_its_verified_timeline_without_widening_access(rig, monkeypatch):
    from test_site_workflows import prepare

    board = "symphony/local-issues?workspace_id=demo&filter_session_ids=one"
    with rig.server() as s:
        owner = s.owner()
        owner.create("peer@example.test")
        peer = s.web("peer@example.test")
        prepare(s, owner)
        key = submit_session_job(owner, "open-selected")
        rig.remote = "completed"
        rig.run(only=key)
        rig.tick()
        active = submit_session_job(owner, "leave-active")
        target = board + "&q=" + key
        original = "symphony/local-issues?workspace_id=demo&receipt_session_id=one&q=" + key
        receipt = owner.get(original)["issues"][0]
        expected = receipt["workspace"]["timeline"]
        assert expected and all(set(step) == {"kind", "at"} for step in expected)
        before = records_digest(rig.station)
        # A detail read must stay on the verified board snapshot. In particular
        # it must not issue a subsequent events() read under a newer revision.
        service = rig.svc
        monkeypatch.setattr(service, "events", lambda *a, **kw: pytest.fail("second snapshot"))
        [picked] = owner.get(target)["issues"]
        assert picked["workspace"]["timeline"] == expected
        assert picked["workspace"]["result_revision"] == receipt["workspace"]["result_revision"]
        assert "timeline" not in call(owner, "jobs/" + key)
        for query in (board, board + "&q=" + key[:15], board + "&q=" + active,
                      "symphony/local-issues?q=" + key, target.replace("=one", "=one,two")):
            rows = owner.get(query)["issues"]
            assert rows and all("timeline" not in row["workspace"] for row in rows)
        assert not peer.get(target)["issues"]
        assert not owner.get(target.replace("=one", "=different"))["issues"]
        assert not owner.get(target.replace("=demo", "=other"))["issues"]
        assert before == records_digest(rig.station)
        owner.call("symphony/local-issue", "DELETE", id=key)
        assert not owner.get(target)["issues"]
        [retained] = owner.get(original)["issues"]
        assert retained["workspace"]["timeline"] == expected


def test_board_delete_terminal_only_preserves_receipts_and_history(rig):
    from test_site_workflows import prepare
    from test_workbench import desktop

    board = "symphony/local-issues"
    remove = "symphony/local-issue"
    batch = board + "/batch-delete"
    with rig.server() as s:
        owner = s.owner()
        owner.create("peer@example.test")
        peer = s.web("peer@example.test")
        prepare(s, owner)
        first = submit_session_job(owner, "visible")
        owner.call(remove, "DELETE", 409, id=first)
        rig.remote = "completed"
        rig.run()
        rig.tick()
        second = submit_session_job(owner, "finished")
        rig.run()
        rig.tick()
        third = submit_session_job(owner, "failed")
        rig.remote = "failed"
        rig.run()
        rig.tick()
        active = submit_session_job(owner, "running")
        rig.remote = "running"
        rig.run()
        rig.tick()
        rows = owner.get(board)["issues"]
        assert [row["state"] for row in rows] == ["running", "failed", "completed", "completed"]
        assert [row["workspace"]["action_policy"]["delete"] for row in rows] == [False, True, True, True]
        assert rig.count("submitTool") == 4
        original = call(owner, "jobs/" + second)
        before = records_digest(rig.station)
        gateway = records_digest(rig.gateway)
        peer.call(remove, "DELETE", 404, id=second)
        owner.call(remove, "DELETE", 400, id=second, identifier=first)
        owner.call(remove, "DELETE", 400, id=second, forget_unresolved_submission=True)
        owner.call(remove, "DELETE", 409, id=active)
        owner.call(batch, status=400, issues=[dict(id=active)])
        owner.call(batch, status=400, issues=[dict(id=first)] * 101, cancel_active=False)
        assert before == records_digest(rig.station)
        device = desktop(s, owner)
        payload = dict(id=second, identifier=second)
        url = "/api/" + remove
        assert device.client.request("DELETE", url, headers=device.auth, json=payload).status_code == 403
        assert device.client.request("DELETE", url, headers=device.headers | {"X-TCode-CSRF":"bad"},
                                     json=payload).status_code == 403
        response = device.client.request("DELETE", url, headers=device.headers, json=payload)
        assert response.status_code == 200 and response.json()["status"] == "deleted"
        assert second not in {issue["identifier"] for issue in owner.get(board)["issues"]}
        assert owner.call(remove, "DELETE", id=second)["status"] == "already_deleted"
        result = owner.call(batch, issues=[dict(id=k) for k in (third, third, active)], cancel_active=False)
        assert result["status"] == "partial"
        assert [item["status"] for item in result["results"]] == ["deleted", "duplicate", "failed"]
        assert result["results"][-1]["status_code"] == 409
        peer_result = peer.call(batch, issues=[dict(id=first)], cancel_active=False)
        assert peer_result["results"][0]["status_code"] == 404
        assert not owner.get(board + "?q=" + second)["issues"]
        receipt = board + "?workspace_id=demo&receipt_session_id=one&q=" + second
        [original_issue] = owner.get(receipt)["issues"]
        assert original_issue["id"] == second and original_issue["state"] == "completed"
        assert not original_issue["workspace"]["action_policy"]["delete"]
        timeline = original_issue["workspace"]["timeline"]
        assert timeline and all(set(item) == {"kind", "at"} for item in timeline)
        assert all("timeline" not in item["workspace"] for item in owner.get(board)["issues"])
        assert peer.client.get("/api/" + receipt, headers=peer.headers).status_code == 404
        for changed in (receipt.replace("=one", "=different"), receipt.replace("=demo", "=other")):
            assert owner.client.get("/api/" + changed, headers=owner.headers).status_code == 404
        assert owner.client.get("/api/" + receipt + "&account=true", headers=owner.headers).status_code == 400
        for filters in ("", "?workspace_id=demo", "?filter_session_ids=one", "?limit=2"):
            assert [row["id"] for row in owner.get(board + filters)["issues"]] == [active, first]
        assert original == call(owner, "jobs/" + second)
        original_runtime = owner.get("runtime/jobs/" + second + "?workspace_id=demo&session_id=one")["job"]
        assert original_runtime["external_id"] == second
        assert original_runtime["metadata"]["site_timeline"] == timeline
        assert gateway == records_digest(rig.gateway)
        assert [t for t, v in records_digest(rig.station).items() if before[t] != v] == ["station_board_dismissal"]
        assert submit_session_job(owner, "finished") == second and rig.count("submitTool") == 4
    with rig.server() as s:
        assert [row["id"] for row in s.owner().get(board)["issues"]] == [active, first]


@pytest.mark.parametrize("failure", ["transient", "persistent", "delete_during_wait"])
def test_busy_session_journal_does_not_lose_or_duplicate_station_job(rig, monkeypatch, failure):
    from test_surface import start
    from tcode_agent.file_lock import StateLockBusy
    from tcode_agent.protocol.compute import ROOT
    from tcode_agent.server import session_lifecycle
    from tcode_agent.server.compute import sessions

    with rig.server() as s:
        owner = s.owner()
        _, sid = start(s, owner)
        original = sessions.session_link
        calls = []
        pending = set()
        monkeypatch.setattr(session_lifecycle, "_SESSION_DELETE_PENDING", pending)

        def contended(actor, key):
            if key == sid:
                calls.append(key)
                if len(calls) == 2 or (failure == "persistent" and len(calls) > 2):
                    if failure == "delete_during_wait":
                        pending.add(key)
                    raise StateLockBusy()
            return original(actor, key)

        monkeypatch.setattr(sessions, "session_link", contended)
        request = data(owner, "busy")
        response = owner.client.post(ROOT + "/jobs", json=request, headers={**owner.headers, "x-tcode-session": sid})
        if failure == "transient":
            assert response.status_code == 201, response.text
            assert submit_session_job(owner, "busy", sid) == response.json()["execution_id"]
            assert len(rig.rows()) == 1
        else:
            if failure == "persistent":
                assert response.status_code == 503 and response.json()["acceptance"] == "rejected"
                assert response.json()["request_id"] == request["request_id"]
            else:
                assert response.status_code == 409
            assert not rig.rows() and not rig.count("submitTool") and not rig.held()


def test_slow_accept_allows_web_reads_but_fences_session_deletion(rig, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading

    from test_surface import start

    with rig.server() as s:
        owner = s.owner()
        _, sid = start(s, owner)
        svc = rig.svc
        accept = svc._accept
        loop = s.client().portal.call(threading.get_ident)
        entered, release = threading.Event(), threading.Event()

        def slow(*args):
            assert threading.get_ident() != loop
            entered.set()
            assert release.wait(5)
            return accept(*args)

        monkeypatch.setattr(svc, "_accept", slow)
        with ThreadPoolExecutor(3) as pool:
            first = pool.submit(submit_session_job, owner, "original", sid)
            try:
                assert entered.wait(3)
                assert owner.get("symphony/local-issues")["issues"] == []
                owner.get("workdirs/demo/session-deletion", 423)
                # Unlike a GET, a mutating request waits on SiteGate while
                # the HTTP submission is pending. Never wait for it here.
                delete = pool.submit(owner.call, "sessions/" + sid, "DELETE", 409)
                replay = pool.submit(submit_session_job, owner, "original", sid)
            finally:
                release.set()
            assert first.result() == replay.result()
            assert "任务看板" in delete.result()["detail"]
        assert len(rig.rows()) == rig.held() == 1 and not rig.sent


def test_deletion_cannot_strand_a_job_in_admission(rig, monkeypatch):
    from test_surface import start
    from test_compute import wait
    from tcode_agent.protocol.compute import ROOT
    from tcode_agent.server import session_lifecycle

    with rig.server() as s:
        owner = s.owner()
        _, sid = start(s, owner)
        with monkeypatch.context() as m:
            m.setattr(session_lifecycle, "_SESSION_DELETE_PENDING", {sid})
            response = owner.client.post(ROOT + "/jobs", json=data(owner, "stale"),
                                         headers={**owner.headers, "x-tcode-session": sid})
            assert response.status_code == 409
            assert not rig.rows() and not rig.count("submitTool") and not rig.held()
        submit_session_job(owner, "ok", sid)
        assert "任务看板" in owner.get("workdirs/demo/session-deletion", 423)["detail"]
        assert "任务看板" in owner.call("workdirs/demo", "DELETE", 423)["detail"]
        assert "任务看板" in owner.call("sessions/" + sid, "DELETE", 409)["detail"]
        rig.remote = "completed"
        rig.run()
        rig.tick()
        assert owner.call("sessions/" + sid, "DELETE")["pending"]
        wait(lambda: not owner.get("sessions/" + sid + "/delete-status")["pending"])
        owner.get("sessions/" + sid, 404)
        assert len(rig.rows()) == 1 and rig.rows()[0]["execution_state"] == "succeeded"


def test_reopened_desktop_and_web_agree_when_timeout_is_not_proof_of_stop(rig):
    from test_site_workflows import prepare
    from test_workspace_page import signed_in
    from tcode_agent.protocol.compute import ROOT

    rig.setup(cancel=False, run_origin="started")
    with rig.server() as server:
        web = server.owner()
        prepare(server, web)
        body = data(web, time_limits=dict(queue_ms=30000, run_ms=20000, total_ms=40000))
        receipt = web.client.post(ROOT + "/jobs", json=body, headers={**web.headers, "x-tcode-session": "one"})
        assert receipt.status_code == 201
        key = receipt.json()["execution_id"]
        rig.run("prepared", step=25000)
    with rig.server():
        rig.t = 29000
        rig.run()
        rig.t, rig.begin = 34000, 32000
        rig.run()
        assert rig.rows()[0]["handoff_state"] == "independent"
        rig.t = 40000
        rig.run()
        assert rig.rows()[0]["reason_code"] == "deadline_unconfirmed"
    with rig.server() as server:
        web = server.owner()
        desktop = signed_in(server, web)
        before = [records_digest(p) for p in (rig.station, rig.gateway)]
        for _ in range(2):
            [issue] = web.get("symphony/local-issues?q=" + key)["issues"]
            proof = issue["workspace"]["handoff"]
            page = desktop.client.post("/api/v1/workbench", headers=desktop.auth,
                                       json=dict(action="jobs", limit=10, after=0))
            [job] = page.json()["result"]["jobs"]
            assert proof["check_state"] == job["check_state"] == "unknown"
            for item in (proof, job["handoff"]):
                assert item["execution_id"] == key and item["handoff_state"] == "unknown"
                assert item["run_deadline_ms"] == 52000
                assert item["time_limits"]["total_deadline_ms"] == 40000
                assert item["time_limits"]["queue_deadline_ms"] == 30000
        assert before == [records_digest(p) for p in (rig.station, rig.gateway)]
        assert rig.count("submitTool") == rig.held() == 1 and not rig.count("cancelTool")


def test_board_read_guard_detects_late_worker_progress(rig, monkeypatch):
    """A deliberately contaminated GET must fail the same invariant as production reads."""
    from test_site_workflows import prepare

    with rig.server() as s:
        owner = s.owner()
        prepare(s, owner)
        key = submit_session_job(owner, "control")
        rig.run()
        rig.tick()
        rig.remote = "completed"
        original = rig.svc.jobs

        def observed():
            before = [records_digest(p) for p in (rig.station, rig.gateway)]
            [row] = owner.get("symphony/local-issues")["issues"]
            assert before == [records_digest(p) for p in (rig.station, rig.gateway)], "GET changed job state"
            return row["state"]

        def lazy(*args, **kwargs):
            rig.run(step=1000, only=key)
            return original(*args, **kwargs)

        assert observed() == "running"
        with monkeypatch.context() as m:
            m.setattr(rig.svc, "jobs", lazy)
            with pytest.raises(AssertionError, match="GET changed job state"):
                observed()
        assert observed() == "completed" and rig.count("submitTool") == 1


def test_repeated_nonempty_gets_never_progress_and_chat_never_dispatches(rig):
    rig.cfg = config(rig.home, queue=8, per_user=5, user_parallel=3)
    rig.setup()
    with rig.server() as s:
        a = s.owner()
        d = Device(s, a).connect()
        rig.remote = "completed"
        for name in ["finished", "timeout", "queue", "running"]:
            reply = call(d, "jobs", data(d, name), 201)
            key = reply["execution_id"]
            if name != "queue":
                rig.run(only=key)
                if name == "timeout":
                    rig.remote = "timed_out"
                if name == "running":
                    rig.remote = "processing"
                rig.run(step=500, only=key)
        rig.svc.paused = True
        first = [records_digest(p) for p in (rig.station, rig.gateway)]
        counts = list(rig.events)
        for _ in range(5):
            for who in (a, d):
                page = call(who, "jobs?limit=2")
                rows = page["jobs"] + call(who, "jobs?after=" + str(page["next"]))["jobs"]
                assert len(rows) == 4
                assert [r["execution_state"] for r in rows] == ["running", "queued", "dispatching", "succeeded"]
                for row in rows:
                    group = "jobs/" + row["execution_id"]
                    assert call(who, "jobs?q=" + row["execution_id"])["jobs"] == [row]
                    assert call(who, group) == call(who, "requests/" + row["request_id"]) == row
                    events = call(who, group + "/events")
                    assert (
                        events["event_cursor"] == row["revision"] and len(events["events"]) == row["revision"]
                    )
                    tail = call(who, group + "/events?after=1")
                    assert events["events"][1:] == tail["events"]
                    call(who, group + "/events?after=1234", status=409)
        assert first == [records_digest(p) for p in (rig.station, rig.gateway)]
        assert counts == rig.events
        call(a, "jobs", data(a, "disabled"), 503)
        # The native board is readable. Direct jobs without a Web session
        # binding must never be presented as a member's session jobs.
        assert a.get("symphony/local-issues")["issues"] == []
        for method in ("POST", "PATCH"):
            a.call("symphony/local-issue", method, 403)
        a.call("symphony/local-issue", "DELETE", 422)
        a.call("symphony/local-issue", "DELETE", 503, id=key)
        assert counts == rig.events and first == [records_digest(p) for p in (rig.station, rig.gateway)]
        # Only a genuine chat submission can deliver a notification. Inspecting
        # an independent job via HTTP must not create an event or dispatch work.
        assert a.get("async-completions") == {"events": [], "unread_count": 0}
        a.get("notifications", 403)
        assert counts == rig.events and first == [records_digest(p) for p in (rig.station, rig.gateway)]
        print("P4_STATION_GET", json.dumps(dict(repeats=5, hashes=first, downstream_delta=0)))
    with rig.server(TCODE_SITE_PROFILE="chat") as s:
        assert rig.svc is None
        call(s.owner(), "jobs", status=503)
        assert first == [records_digest(p) for p in (rig.station, rig.gateway)] and counts == rig.events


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


def test_file_access_independent_immutable_inputs_and_revoke(rig, monkeypatch):
    from test_site_files import operation

    policy = rig.home / "policy.json"
    rig.cfg = config(rig.home, files=True)
    set_target(rig.home, token_env="TCODE_COMPUTE_DEMO")
    with rig.server(TCODE_SITE_FILES="lab", TCODE_COMPUTE_DEMO="isolated-test-secret") as s:
        a = s.owner()
        d = Device(s, a).connect()
        body = filedata(d)
        info = body["inputs"][0]
        for delta in (
            {"size": 10},
            {"sha256": "sha256:" + "a" * 64},
            {"ref": {**info["ref"], "version": "invalid"}},
        ):
            call(d, "jobs", {**body, "inputs": [{**info, **delta}]}, 404 if "ref" in delta else 409)
        set_target(rig.home, members={"lab": []})
        call(d, "jobs", body, 403)
        set_target(rig.home, members={"lab": ["*"]})
        policy.write_text(json.dumps({"lab": {a.uid: dict(access="read", revision="r0")}}))
        monkeypatch.setenv("TCODE_SITE_FILE_POLICY", str(policy))
        assert len(call(d, "targets")["targets"]) == 1
        call(d, "jobs", body, 403)
        assert not rig.rows() and not rig.held()
        policy.write_text(json.dumps({"lab": {a.uid: dict(access="owner", revision="r1")}}))
        first = call(d, "jobs", body, 201)
        d.adopt(d.refresh())
        assert call(d, "jobs", body) == first
        retained = operation(a, "open")["binding"]
        operation(a, "delete", 409, binding=retained, ref=info["ref"])
        policy.write_text("{}")
        assert not rig.run(required=False) and rig.rows()[0]["fence"] == 0
        rig.tick()
        assert rig.held() and not rig.sent and not rig.jobs()
        policy.write_text(json.dumps({"lab": {a.uid: dict(access="owner", revision="r1")}}))
        rig.tick(4)
        assert not rig.sent
        rig.trace("file-withdrawal")


def test_two_sites_scope_and_external_switch(rig):
    with rig.server("s1") as a:
        web = a.owner()
        device = Device(a, web).connect()
        body = data(device)
        first = call(device, "jobs", body, 201)
        set_target(rig.home, external=False)
        call(device, "jobs", {**body, "request_id": "new"}, 403)
        assert not call(device, "targets")["targets"]
        inner = call(web, "jobs", {**body, "request_id": "new"}, 201)
        assert inner["source"] == "site" and first["source"] == "desktop"
        assert not rig.run(only=first["execution_id"], required=False)
        assert rig.rows()[0]["fence"] == 0
        rig.run(only=inner["execution_id"])
        assert rig.held() == 2 and rig.count("submitTool") == 1
    set_target(rig.home, external=True)
    with rig.server("s2") as b:
        device = Device(b, b.owner()).connect()
        second = call(device, "jobs", body, 201)
        assert second["instance_id"] != first["instance_id"] and second["execution_id"] != first["execution_id"]
        assert second["request_digest"] != first["request_digest"]
        call(device, "jobs/" + first["execution_id"], status=404)
        rig.run()
        assert rig.count("submitTool") == 2
        rig.trace("s2")


@pytest.mark.parametrize(
    "failure",
    [
        "missing",
        "null",
        "wrong_type",
        "files_hash",
        "schema_hash",
        "contract_digest",
        "version",
        "disabled",
        "target",
        "parameters",
        "both",
        "malformed",
        "output",
        "operator",
        "no_key",
    ],
)
def test_contract_rechecked_at_first_and_last_boundary(rig, failure):
    with rig.server() as s:
        user = s.owner()
        request = data(user)
        accepted = call(user, "jobs", request, 201)
        trial = {**request, "request_id": "trial"}
        if failure in ("missing", "null", "wrong_type", "both", "malformed", "output"):
            raw = json.loads(rig.declaration.read_bytes())
            tool = raw["targets"][0]["tools"][0]
            if failure == "missing":
                del tool["files"]
            elif failure == "output":
                tool["output"]["contract"] = "artifact-bundle-v1"
            else:
                tool["files"] = {
                    "null": None,
                    "wrong_type": "",
                    "both": [dict(kind="file", pointer="/numbers", transport="artifact")] * 2,
                    "malformed": [{}],
                }[failure]
            rig.declaration.write_text(json.dumps(raw))
        elif failure in ("files_hash", "schema_hash", "contract_digest"):
            set_target(rig.home, **{failure: "broken"})
        elif failure == "disabled":
            set_target(rig.home, enabled=False)
        elif failure == "version":
            set_target(rig.home, revision="r2")
        elif failure == "target":
            set_target(rig.home, url="http://127.0.0.1:11111/mcp")
        elif failure == "operator":
            set_target(rig.home, url="http://192.0.2.1:12345/mcp")
        elif failure == "no_key":
            set_target(rig.home, token_env="BAD_VALUE")
        else:
            trial["parameters"] = {"numbers": [0], "_tcode_context": {"anything": 1}}
            call(user, "jobs", trial, 400)
            assert call(user, "jobs", request) == accepted
            return
        call(user, "jobs", trial, 409)
        rig.tick()
        assert len(rig.rows()) == 1 and not rig.jobs() and rig.count("submitTool") == 0
        assert rig.rows()[0]["check_state"] == "unknown"


def test_dynamic_context_frozen_and_owned(rig):
    target = json.loads(rig.declaration.read_bytes())
    target["targets"][0]["dynamic_headers"] = {"X-Project": dict(variable="project", description="project")}
    rig.declaration.write_text(json.dumps(target))
    set_target(rig.home, values={"project": ["p1", "p2"]}, context_revision="r1")

    def ctx(value, revision="r1"):
        return dict(context_revision=revision, values={"project": value})

    with rig.server() as s:
        d = Device(s, s.owner()).connect()
        original = data(d, call_context=ctx("p1"))
        first = call(d, "jobs", original, 201)
        d.adopt(d.refresh())
        assert call(d, "jobs", original) == first
        for value in [ctx("p2"), ctx("p1", "r2")]:
            assert (
                call(d, "jobs", {**original, "call_context": value}, 409)["reason_code"]
                == "idempotency_conflict"
            )
        new = {**original, "request_id": "new"}
        call(d, "jobs", {**new, "call_context": ctx("x")}, 403)
        call(d, "jobs", {**new, "call_context": ctx("p1", "r0")}, 409)
        call(d, "jobs", {**new, "call_context": {**ctx("p1"), "url": "local"}}, 400)
        call(d, "jobs", {**new, "call_context": ctx("p2")}, 201)
        rig.run("prepared")
    with rig.server() as s:
        rig.remote = "completed"
        rig.tick(6)
        assert [e[3]["values"]["project"] for e in rig.events if e[0] == "submitTool"] == ["p1", "p2"]
        assert len(rig.usage()) == 2 and len({j["digest"] for j in rig.jobs()}) == 2
        assert call(s.owner(), "jobs", original)["request_digest"] == first["request_digest"]
        rig.trace("project-context")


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


def test_site_directory_is_not_an_alternate_direct_transport(rig, monkeypatch):
    from tcode_agent.mcp.custom_targets import discover
    from tcode_agent.mcp.manager_auto import MCPManager
    from tcode_agent.mcp.site_targets import reserved
    from tcode_agent.server.job_protocol import _client
    from tcode_agent.server.managed_job_protocol import configured_async_targets
    from tcode_agent.workspace.input_resources import (
        declared_resource_paths,
        prepare_input_file_contract,
    )

    with rig.server() as s:
        server = json.loads(rig.path.read_bytes())["targets"][0]
        name = server["id"]
        entries = {
            name: dict(url=server["url"], invocation_mode="direct"),
            "alias": dict(url="http://localhost:10231/mcp", invocation_mode="async"),
            "external": dict(url="https://third-party.test:10231/mcp", invocation_mode="async"),
        }
        monkeypatch.setattr(MCPManager, "_server_configs", entries)
        monkeypatch.setenv("SYMPHONY_ALLOW_NON_DIRECT_MCP", "1")
        assert not MCPManager._is_direct_call_allowed(name)
        assert not MCPManager._is_direct_call_allowed("alias")
        assert not reserved("external", entries["external"]["url"])
        assert list(configured_async_targets(entries)) == ["external"]
        for checked in (name, "alias"):
            with pytest.raises(ValueError):
                _client({**entries[checked], "_station": True})
            with pytest.raises(ValueError):
                asyncio.run(discover(entries[checked]))
        with pytest.raises(ValueError):
            asyncio.run(prepare_input_file_contract(name, "sum_numbers", {}, None))
        with pytest.raises(ValueError):
            declared_resource_paths(name, "sum_numbers", {}, legacy=True)
        assert not rig.events
        user = s.owner()
        call(user, "jobs", data(user), 201)
        rig.run()
        assert rig.count("submitTool") == 1
        set_target(rig.home, enabled=False)
        assert reserved("alias", "http://127.0.0.1:10231/mcp")
        monkeypatch.delenv("TCODE_SITE_ORIGIN")
        assert not reserved(name, server["url"])
        assert MCPManager._is_direct_call_allowed(name)
        assert "alias" in configured_async_targets(entries)


def test_standalone_gateway_and_registered_jobs_share_storage_without_reassignment(rig):
    from tcode_agent.server.job_protocol import JobProtocol

    with rig.server(TCODE_SITE_COMPUTE="") as s:
        assert rig.svc is None
        path = s.root / storage.GATEWAY
        path.parent.mkdir(mode=0o700)
        ordinary = JobProtocol(path.parent)
        prior = dict(job_id="legacy", status="completed", result={"sum": 25})
        with ordinary.db() as db:
            ordinary.save(db, prior)
        original = select(path, "SELECT * FROM jobs")
    with rig.server() as s:
        user = s.owner()
        accepted = call(user, "jobs", data(user), 201)
        rig.run()
        gateway = select(path, "SELECT id FROM jobs WHERE id<>?", "legacy")[0]["id"]
        with ordinary.db() as db:
            assert ordinary.load(db, "legacy") == prior
            with pytest.raises(ValueError):
                ordinary.load(db, gateway)
            with pytest.raises(ValueError):
                ordinary.save(db, dict(job_id=gateway, status="failed"))
            ordinary.save(db, dict(job_id="second", status="queued"))
        assert call(user, "requests/req-1")["execution_id"] == accepted["execution_id"]
    with rig.server() as s:
        rig.remote = "completed"
        rig.tick()
        assert call(s.owner(), "requests/req-1")["execution_state"] == "succeeded"
        assert select(path, "SELECT * FROM jobs WHERE id='legacy'") == original
        assert len(select(path, "SELECT 1 FROM jobs")) == 3
        assert rig.count("submitTool") == 1


def test_pending_protection_requires_intact_owned_commit_and_never_dispatches_early(rig, monkeypatch):
    rig.remote = "completed"
    with rig.server() as s:
        who = s.owner()
        who.create("other@example.test")
        body = data(who)

        def drop(_):
            raise OSError("guard publication interrupted")

        with monkeypatch.context() as m:
            m.setattr(rig.svc.store, "_confirm", drop)
            reply = call(who, "jobs", body, 202)
        route = "requests/" + body["request_id"]
        for result in (reply, call(who, route, status=202), call(who, "jobs", body, 202)):
            assert result["request_id"] == body["request_id"]
            assert result["acceptance"] == "pending" and result["handoff_state"] == "unknown"
            assert result["reason_code"] == "protection_pending" and result["next_action"] == "lookup"
            assert not result["retryable"] and len(result["trace_id"]) == 32
            assert "execution_id" not in result
        other = call(s.web("other@example.test"), route, status=404)
        assert other["reason_code"] == "resource_unavailable" and "request_id" not in other
        assert call(who, "jobs")["jobs"] == [] and not rig.svc.claim()
        assert rig.held() == 1 and not rig.sent
    with rig.server() as s:
        rig.tick(4)
        result = call(s.owner(), route)
        assert result["execution_state"] == "succeeded" and len(rig.rows()) == 1
        assert not rig.held() and rig.count("submitTool") == 1
        rig.trace("protection-pending")


def test_disabled_entry_allows_only_authorized_lookup(rig):
    with rig.server() as s:
        who = s.owner()
        body = data(who)
        row = call(who, "jobs", body, 201)
        key = "jobs/" + row["execution_id"]
        set_target(rig.home, enabled=False)
        assert not call(who, "targets")["targets"]
        for prior in (call(who, key), call(who, "jobs", body), call(who, "jobs")["jobs"][0]):
            assert prior["execution_id"] == row["execution_id"] and not prior["allowed_actions"]
            assert prior["check_state"] == "unknown"
        assert call(who, key + "/actions", action(row), 409)["reason_code"] == "contract_changed"
        call(who, "jobs", {**body, "request_id": "new"}, 409)
        set_target(rig.home, members={})
        call(who, key, status=404)
        call(who, "jobs", body, 404)
        assert not call(who, "jobs")["jobs"]
        assert not rig.sent and len(rig.rows()) == 1 and rig.held() == 1


@pytest.mark.parametrize("missing", ["space_pins", "space_reservations", "space_jobs"])
def test_lost_file_authority_blocks_inventory_and_handoff(rig, missing):
    from collections import Counter

    from tcode_agent.maintenance.compute import inventory

    rig.cfg = config(rig.home, files=True)
    set_target(rig.home, token_env="TCODE_COMPUTE_DEMO")
    with rig.server(TCODE_SITE_FILES="lab", TCODE_COMPUTE_DEMO="fixture") as s:
        a = s.owner()
        body = filedata(a)
        call(a, "jobs", body, 201)
        [path] = list((s.root / ".tcode/site-files/owners").glob("*/artifacts.sqlite3"))

        def check():
            # Inventory runs against independent copies only, even in this test.
            target = rig.home / "offline"
            for file in (path, rig.station, rig.gateway):
                clone = target / file.relative_to(s.root)
                clone.parent.mkdir(exist_ok=True, parents=True)
                shutil.copyfile(file, clone)
            issues = set()
            inventory(target, rig.svc.owner, Counter(), issues)
            return issues

        assert not check()
        from contextlib import closing

        with closing(sqlite3.connect(path)) as db, db:
            assert db.execute("DELETE FROM " + missing).rowcount == 1
        assert check() == {"compute_receipts_unverified"}
        assert not rig.run(required=False) and rig.rows()[0]["fence"] == 0
        rig.tick(2)
        assert not rig.jobs() and not rig.sent and rig.held() == 1
        assert rig.rows()[0]["check_state"] == "unknown"


def test_lease_heartbeat_fence_and_late_response(rig):
    with rig.server() as s:
        user = s.owner()
        original = call(user, "jobs", data(user), 201)
        svc = rig.svc
        first = svc.claim()
        assert first and svc.claim() is None
        rig.t = first["lease_until_ms"] // 3
        svc.renew(first)
        renewed = rig.rows()[0]
        assert renewed["lease_until_ms"] > first["lease_until_ms"]
        assert first["revision"] == renewed["revision"] == original["revision"]
        assert renewed["dispatch_revision"] > first["dispatch_revision"]
        assert call(user, "requests/req-1") == original
        rig.t = first["lease_until_ms"]
        assert svc.claim() is None
        rig.t = renewed["lease_until_ms"]
        second = svc.claim()
        assert second["fence"] == first["fence"] + 1 and second["holder"] != first["holder"]
        for fn in (svc.renew, svc.current, lambda v: svc.terminal(v, "failed", "stale")):
            with pytest.raises(Rejected):
                fn(first)
        before = rig.rows()
        s.client().portal.call(svc.work, first)
        assert before == rig.rows() and not rig.sent and not rig.jobs()
        s.client().portal.call(svc.work, second)
        # The original queue deadline still applies even if a valid lease was renewed.
        assert rig.rows()[0]["execution_state"] == "failed"
        assert rig.rows()[0]["reason_code"] == "expired_before_send"
        assert not rig.sent and not rig.usage()
        rig.trace("lease-fence")


@pytest.mark.parametrize("permanent", [True, False])
def test_dead_letter_and_persisted_retry_budget(rig, monkeypatch, permanent):
    """A permanently invalid envelope cannot starve the next owner or retry on restart."""
    rig.cfg = config(rig.home, queue=4, per_user=2, parallel=1, user_parallel=1)
    rig.setup(time_limits=dict(queue_ms=300000, run_ms=300000, total_ms=600000))
    rig.remote = "completed"
    original = Gateway.invoke
    failures = []

    async def fault(self, target, context, timeout, method, args, **kwargs):
        if method == "submitTool" and args["arguments"]["numbers"] == [1]:
            failures.append(rig.t)
            if permanent:
                raise Rejected(422, "invalid_contract")
            raise TimeoutError("connection before send")
        return await original(self, target, context, timeout, method, args, **kwargs)

    monkeypatch.setattr(Gateway, "invoke", fault)
    with rig.server() as s:
        who = s.owner()
        who.create("b@example.test")
        bad = call(who, "jobs", data(who, parameters={"numbers": [1]}), 201)
        key = bad["execution_id"]
        b = s.web("b@example.test")
        ok = call(b, "jobs", data(b, "clean"), 201)
        rig.run(only=key)
        [first, _] = rig.rows()
        if not permanent:
            assert first["queue_state"] == "reconcile" and first["retries"] == 1
            assert 250 <= first["next_ms"] <= 500
        assert rig.jobs()[0]["send_phase"] == "prepared"
    with rig.server():
        from tcode_agent.server.compute.dispatch import RETRY_LIMIT

        if not permanent:
            assert not rig.run(only=key, required=False) and rig.rows()[0]["next_ms"] == first["next_ms"]
            for _ in range(2 * RETRY_LIMIT):
                row = rig.rows()[0]
                if row["queue_state"] == "dead":
                    break
                assert row["next_ms"] > rig.t
                rig.t = row["next_ms"]
                rig.run(only=key)
        dead = rig.rows()[0]
        assert dead["queue_state"] == "dead" and dead["next_ms"] is None
        assert len(failures) == dead["retries"] == (1 if permanent else RETRY_LIMIT)
        assert not rig.sent
        rig.tick(3)
        assert rig.count("submitTool") == 1 and len(rig.usage()) == 1
        assert rig.usage()[0]["execution_id"] == ok["execution_id"] and rig.held() == 1
    with rig.server() as s:
        rig.tick(3, 65000)
        assert not rig.run(only=key, required=False)
        assert rig.rows()[0] == dead and rig.count("submitTool") == 1
        frozen = call(s.owner(), "requests/req-1")
        assert frozen["check_state"] == "unknown" and not frozen["allowed_actions"]
        print(
            "P4_DLQ",
            json.dumps(
                dict(
                    permanent=permanent,
                    attempts=failures,
                    blocked=key,
                    other_completed=ok["execution_id"],
                    held=rig.held(),
                    state=dead["queue_state"],
                )
            ),
        )


def test_real_probe_resumes_original_acceptance_before_reopening(rig, monkeypatch):
    from test_compute import service

    from tcode_agent.maintenance import compute

    rig.live = True
    with service(rig.home) as (port, worker):
        rig.cfg = config(rig.home, port)
        with rig.server() as s:
            who = s.owner()
        snap = freeze_and_reopen(rig, monkeypatch)
        args = dict(snapshot=snap, tenant=who.tid, user=who.uid, target="numbers")
        original = compute.probe

        async def broken(station, *values):
            def interrupt(name, key):
                if name == "accepted":
                    raise Rejected(503, "site_unavailable")

            station.before = interrupt
            return await original(station, *values)

        with monkeypatch.context() as m:
            m.setattr(compute, "probe", broken)
            assert review(rig, "probe", **args) == 2
        [prior] = rig.rows()
        assert not rig.jobs() and not select(worker, "SELECT * FROM jobs")
        with rig.server() as s:
            assert rig.svc is None
        assert review(rig, "probe", **args) == 0
        assert review(rig, "probe", **args) == 0
        [row] = rig.rows()
        [job] = rig.jobs()
        [actual] = select(worker, "SELECT * FROM executions")
        assert (
            row["execution_id"] == prior["execution_id"] and row["run_id"] == prior["run_id"] == job["run_id"]
        )
        assert actual["job_id"] == job["remote_id"]
        assert not rig.held() and len(rig.usage()) == 1 and row["execution_state"] == "succeeded"
        print(
            "P4_REAL_PROBE",
            json.dumps(
                dict(
                    request=row["request_id"],
                    run=row["run_id"],
                    execution=row["execution_id"],
                    remote=actual["job_id"],
                    accepted=1,
                    computed=1,
                    usage=1,
                )
            ),
        )


def test_missing_optional_compute_dependency_only_disables_compute(rig, monkeypatch):
    from tcode_agent.server.compute import api

    with monkeypatch.context() as m:
        m.setattr(api, "find_spec", lambda name: None)
        with rig.server() as s:
            assert not rig.svc and not rig.station.exists() and not rig.gateway.exists()
            user = s.owner()
            call(user, "jobs", status=503)
            assert user.get("auth/me")["user"]["user_id"] == user.uid
    with rig.server() as s:
        member = s.owner()
        task = data(member)
        accepted = call(member, "jobs", task, 201)
    with monkeypatch.context() as m:
        m.setattr(api, "find_spec", lambda name: None)
        with rig.server() as s:
            user = s.owner()
            assert not call(user, "targets")["targets"]
            receipt = call(user, "requests/req-1")
            assert receipt["execution_id"] == accepted["execution_id"] and not receipt["allowed_actions"]
            call(user, "jobs", {**task, "request_id": "new"}, 503)
            assert not rig.sent and rig.held() == 1


@pytest.mark.parametrize("check, status, kind", [
    ("known", "running", "running"), ("unknown", "pending", "unknown"),
])
def test_runtime_and_timeline_wait_for_publication(check, status, kind):
    from tcode_agent.server.compute.sessions import _job_status, _timeline

    event = dict(execution_state="succeeded", publication_state="pending", check_state=check, updated_ms=1000)
    assert _job_status(event) == status
    assert _timeline([event])[0]["kind"] == kind
    event.update(publication_state="published", check_state="known")
    assert _job_status(event) == "completed"
    assert _timeline([event])[0]["kind"] == "published"


@pytest.mark.parametrize(("check", "reason", "expired"), [
    ("known", "expired_before_send", True),
    ("unknown", "expired_before_send", False),
    ("known", "outcome_unknown", False),
])
def test_station_chat_only_confirms_non_execution_on_proven_queue_expiry(check, reason, expired):
    from tcode_agent.server.compute.completions import _continuation

    job = dict(execution_id="exec-" + "1" * 32, target_id="demo", execution_state="failed",
               check_state=check, reason_code=reason)
    spec = dict(target=dict(label="Demo", tool="summary"), session=dict(session_id="test"))
    event = _continuation(job, spec, None)
    assert ("排队超时，未执行" in event["error_summary"]) == expired
    assert event["can_continue"] is False


def test_index_after_acceptance_waits_out_a_short_session_lock_off_loop(rig, monkeypatch):
    from threading import Lock

    from test_site_workflows import prepare

    from tcode_agent.file_lock import state_thread_lock
    from tcode_agent.protocol.compute import ROOT
    from tcode_agent.server.compute import sessions

    with rig.server() as s:
        user = s.owner()
        prepare(s, user)
        original = sessions.index_receipt
        loop = s.client().portal.call(asyncio.get_running_loop)
        calls = []

        def contended(actor, link, result):
            calls.append(result["execution_id"])
            gate = Lock()
            gate.acquire()
            loop.call_soon_threadsafe(gate.release)
            with state_thread_lock(gate):
                return original(actor, link, result)

        monkeypatch.setattr(sessions, "index_receipt", contended)
        body = data(user)
        for expected in (201, 200):
            response = user.client.post(
                ROOT + "/jobs", json=body, headers={**user.headers, "x-tcode-session": "one"}
            )
            assert response.status_code == expected
            assert not response.json().get("link_pending")
        key = response.json()["execution_id"]
        assert calls == [key, key] and len(rig.rows()) == 1
        assert user.get(f"runtime/jobs/{key}?session_id=one&workspace_id=demo")["job"]["cursor"] == 1


def test_same_session_post_can_finish_an_interrupted_link_without_reassigning(rig, monkeypatch):
    from test_site_workflows import prepare

    from tcode_agent.protocol.compute import ROOT
    from tcode_agent.server.compute import sessions
    from tcode_agent.session.store_sqlite import SessionSQLiteStore

    def interrupted(*_):
        raise OSError("interrupted after acceptance")

    with rig.server() as s:
        user = s.owner()
        user.create("peer@example.test")
        peer = s.web("peer@example.test")
        path = prepare(s, user)
        SessionSQLiteStore.upsert(
            dict(id="sibling", workspace_id="demo", workdir=str(path), tenant_id=user.tid,
                 user_id=user.uid, metadata={"workspace_generation": 1, "private_site": user.user["instance_id"]}),
            str(s.root),
        )
        body = data(user)

        def submit(sid, status):
            response = user.client.post(
                ROOT + "/jobs", json=body, headers={**user.headers, "x-tcode-session": sid}
            )
            assert response.status_code == status, response.text
            return response.json()

        with monkeypatch.context() as patch:
            patch.setattr(sessions, "index_receipt", interrupted)
            initial = submit("one", 201)
        key = initial["execution_id"]
        assert initial["link_pending"]
        # A missing secondary index must neither hide a valid receipt nor authorize writes.
        url = f"runtime/jobs/{key}?session_id=one&workspace_id=demo"
        before = records_digest(rig.station)
        for _ in range(2):
            job = user.get(url)["job"]
            assert job["cursor"] == 0 and not job["cancellation_supported"]
            assert job["metadata"]["site_timeline"] and job["metadata"]["link_pending"]
            assert job["external_id"] == key and job["session_id"] == "one"
        user.get(url.replace("demo", "other"), 404)
        peer.get(url, 404)
        user.get(url.replace("one", "sibling"), 404)
        user.get(url.replace(key, "exec-" + "0" * 32), 404)
        with monkeypatch.context() as patch:
            original = sessions.session_link

            def new_generation(actor, sid):
                root, link = original(actor, sid)
                return root, {**link, "generation": link["generation"] + 1}

            patch.setattr(sessions, "session_link", new_generation)
            user.get(url, 404)
        assert user.client.post(
            f"/api/runtime/jobs/{key}/cancel", headers=user.headers,
            json=dict(session_id="one", workspace_id="demo", expected_cursor=0,
                      operation_id="no-index", expected_revision=job["revision"], attempt=1),
        ).status_code == 404
        assert records_digest(rig.station) == before
        assert not (path / "tmp" / "shared_tracker.sqlite").exists()
        submit("another", 409)
        assert call(user, "requests/req-1")["execution_id"] == key
        for _ in range(2):
            again = submit("one", 200)
            assert again["execution_id"] == key and not again.get("link_pending")
        assert user.get(f"runtime/jobs/{key}?session_id=one&workspace_id=demo")["job"]["cursor"] == 1
        rig.run()
        assert rig.count("submitTool") == 1


@pytest.mark.parametrize(
    "task_status,receipt,workflow,step",
    [
        ("running", {}, "running", "in_progress"),
        ("completed", {}, "completed", "completed"),
        ("completed", {"state": "pending"}, "collecting", "in_progress"),
        ("running", {"state": "pending"}, "collecting", "in_progress"),
        ("cancelled", {"state": "confirmed"}, "cancelled", "failed"),
        ("completed", {"state": "already_terminal", "remote_status": "completed"}, "completed", "completed"),
        ("failed", {"state": "already_terminal", "remote_status": "failed"}, "failed", "failed"),
        ("completed", {"state": "already_terminal"}, "cancelled", "failed"),
    ],
)
def test_local_continuation_uses_receipt_not_request(monkeypatch, task_status, receipt, workflow, step):
    import copy

    from tcode_agent.server import workflow_runtime
    from tcode_agent.task.orchestration import _continuation_step

    task = {
        "status": task_status,
        "job_ref": {"job_id": "job-1"},
        "workspace": {"transfer_state": "ready", "cancellation": {"request_id": "asked", **receipt}},
    }
    before = copy.deepcopy(task)
    monkeypatch.setattr(workflow_runtime, "workflow_async_ref_task", lambda *a: task)
    state, details = workflow_runtime.workflow_async_ref_status({}, workdir="", deps=None)
    assert (state, _continuation_step(task).value) == (workflow, step)
    assert task == details["task"] == before


@pytest.mark.parametrize("timeout_ms", [1900, 9200])
def test_preflight_timeout_refuses_this_attempt_only(rig, monkeypatch, timeout_ms):
    config = json.loads(rig.path.read_bytes())
    config["network_ms"] = {"query": timeout_ms}
    rig.path.write_text(json.dumps(config))
    attempts = []

    async def offline(_gateway, _target, _context, timeout, action, _args):
        attempts.append((action, timeout))
        raise TimeoutError()

    with rig.server() as s:
        user = s.owner()
        body = data(user)
        with monkeypatch.context() as patch:
            patch.setattr(Gateway, "invoke", offline)
            refusal = call(user, "jobs", body, 503)
        assert attempts == [("describe", timeout_ms)]
        assert refusal["acceptance"] == "rejected" and refusal["request_id"] == body["request_id"]
        assert refusal["retryable"] is False
        assert not rig.rows() and not rig.held() and not rig.jobs()
        assert call(user, "jobs", body, 201)["execution_id"] == call(user, "jobs", body)["execution_id"]
        rig.run()
        assert len(rig.jobs()) == rig.count("submitTool") == 1
