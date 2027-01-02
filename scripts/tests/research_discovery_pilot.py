"""Secondary R8/D10 check on local SQLite measurements, without any external service.

Choose an unused RESEARCH_SQLITE_PILOT directory, run this file once to register
the design, then run it with pytest and tests on PYTHONPATH. The data generator
is synthetic. Measurements come from real queries, not a model or fixture replay.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import random
import re
import secrets
import sqlite3
import time


def signature():
    repository = Path(__file__).resolve().parents[2]
    inputs = (
        "scripts/tests/research_discovery_pilot.py", "tests/test_research_discovery.py",
        "tests/test_research_runtime.py", "tcode_agent/research/discovery_match.py",
        "tcode_agent/research/discovery.py", "tcode_agent/research/discovery_sources.py",
        "tcode_agent/research/decision_materials.py", "tcode_agent/server/research_decision_api.py",
    )
    return {k: hashlib.sha256((repository / k).read_bytes()).hexdigest() for k in inputs}


def folder():
    return Path(os.environ["RESEARCH_SQLITE_PILOT"]).resolve()


def output(name, value):
    with (folder() / name).open("x", encoding="utf8") as f:
        json.dump(value, f, ensure_ascii=False, sort_keys=True, indent=2)
        f.write("\n")


def register():
    folder().mkdir(mode=0o700)
    seed = secrets.token_hex(16)
    rng = random.Random(seed)
    configurations = [
        dict(order=list(order), n=n, buckets=buckets, seed=rng.getrandbits(63))
        for order in (("cover", "scan"), ("scan", "cover"))
        for n in (1024, 2048, 4096)
        for buckets in (16, 32, 64, 128, 256)
        for _ in range(2)
    ]
    rng.shuffle(configurations)
    assert len({x["seed"] for x in configurations}) == 60
    output("protocol.json", dict(
        at=time.time(), seed=seed, sources=signature(), sqlite=sqlite3.sqlite_version,
        population=configurations, task="Local opposite movements relative to one shared control",
        unit="SQLite VM instructions per query measured by set_progress_handler",
        baseline="single column index", outcome="exact signed step differences in paired queries",
        gates=["no lead for copy, insufficient sample, unbound observation or changed conditions",
               "one signed contrast, both original sources and one baseline if directions disagree",
               "no second lead on repetition", "withdrawal disables action", "zero model, workflow and delivery"],
        exclusion="none, retain each failed attempt, no substitution, one workload family",
        scope="manual local review on disposable projects, no open text or causal inference",
    ))
    print("Registered", len(configurations), hashlib.sha256((folder() / "protocol.json").read_bytes()).hexdigest())


def measure(spec):
    rng = random.Random(spec["seed"])
    rows = [(i % spec["buckets"], rng.randrange(1000)) for i in range(spec["n"])]
    rng.shuffle(rows)
    indexes = {"control": "INDEXED BY one_key", "cover": "INDEXED BY both_keys", "scan": "NOT INDEXED"}
    readings = {k: [] for k in indexes}
    probes = rng.sample(range(spec["buckets"]), 5)
    with closing(sqlite3.connect(":memory:", cached_statements=0)) as db:
        db.execute("CREATE TABLE events(k INTEGER, v INTEGER)")
        db.executemany("INSERT INTO events VALUES(?,?)", rows)
        db.execute("CREATE INDEX one_key ON events(k)")
        db.execute("CREATE INDEX both_keys ON events(k,v)")

        def tick():
            nonlocal steps
            steps += 1
            return 0

        for probe in probes:
            reference = sum(v for k, v in rows if k == probe)
            for name in rng.sample(list(indexes), len(indexes)):
                steps = 0
                db.set_progress_handler(tick, 1)
                value, = db.execute("SELECT sum(v) FROM events " + indexes[name] + " WHERE k=?", (probe,)).fetchone()
                db.set_progress_handler(None, 0)
                assert value == reference and steps > 0
                readings[name].append(steps)
    return readings


if __name__ == "__main__":
    register()
else:
    import pytest
    from test_research_discovery import act, inspect, view
    from test_research_runtime import evidence, lab_account as lab_account, ok, SETTINGS, REMINDERS


    @pytest.mark.parametrize("index", range(60))
    def test_D10_E10_local_measurements(index, lab_account):
        protocol = json.loads((folder() / "protocol.json").read_text())
        assert protocol["sources"] == signature() and protocol["sqlite"] == sqlite3.sqlite_version
        spec = protocol["population"][index]
        observed = measure(spec)
        body = dict(index=index, seed=spec["seed"], observed=observed, measured_at=time.time())
        output(f"read-{index:02}.json", body)
        first, second = spec["order"]
        diffs = [sum(observed[key])-sum(observed["control"]) for key in (first, second)]
        expected = int(diffs[0] * diffs[1] < 0)
        s = lab_account
        s.path = s.url + "/discoveries"
        s.q = ok(s.api.post(s.url + "/questions", json=dict(
            operation_id="topic", text="检索时不同索引方案相对基线的开销变化方向是否一致？",
            purpose="检查相反变化", revisit_when=dict(type="manual"),
        )))["question"]["question_id"]

        def upload(key, values, base="", condition="local"):
            batch = dict(kind="measurement", metric="指令数", unit="步", method="sqlite3.progress",
                         conditions=condition, request_id="req-"+key, label=key, values=values, min_repeats=3)
            return evidence(s, s.q, key, source=key, field="", value="", intent="save", kind="batch",
                            baseline_id=base, batch=batch)["input_id"]

        assert not view(s)["active"] and not view(s)["permitted"]
        base = upload("before", observed["control"])
        a = upload("first", observed[first], base)
        upload("same", observed[first][::-1], base)
        upload("short", observed[second][:2], base)
        upload("unbound", observed[second])
        upload("unknown-conditions", observed[second], base, "different")
        prior = inspect(s, 0)
        assert not prior["created"]
        b = upload("second", observed[second], base)
        result = inspect(s, 1)
        assert len(result["created"]) == expected
        item = None
        if expected:
            item, = view(s)["items"]
            assert item["kind"] == "measured" and not item["inactive"]
            assert {r["key"] for r in item["sources"]} == {a,b}
            assert {r["baseline_id"] for r in item["sources"]} == {base}
            # Check the two numbers as the user sees them, in source order.
            shown = [float(x) for x in re.findall(r"[+-]\d+(?:\.\d+)?", item["change"])]
            by_source = {a:diffs[0]/5, b:diffs[1]/5}
            assert shown == [by_source[r["key"]] for r in item["sources"]]
            assert "步" in item["change"] and item["stop"] and item["check"]
        upload("reordered", observed[second][::-1], base)
        repeated = inspect(s, 2)
        assert not repeated["created"]
        evidence(s, s.q, "withdraw", kind="withdraw", reason="原始基线待复核", supersedes_id=base)
        if item:
            assert view(s)["items"][0]["inactive"]
            act(s, result["created"][0], "track", 409)
        assert not ok(s.api.get(s.url + "/execution"))["offers"]
        assert not ok(s.api.get(s.url + "/experiments"))["experiments"]
        assert not ok(s.api.get(SETTINGS))["entries"] and not ok(s.api.get(REMINDERS))["entries"]
        output(f"report-{index:02}.json", dict(
            index=index, seed=spec["seed"], expected=expected, deltas=[v/5 for v in diffs], base=base,
            first=a, second=b, question=s.q, before=prior, result=result, repeated=repeated,
            finding=item, withdrawal_blocked=bool(item), experiments=0, offers=0, deliveries=0, requests=0,
        ))
