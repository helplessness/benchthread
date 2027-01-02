"""D05. Compare two local source trees under one interpreter on disposable workspaces.

Run from the repository, with the previously sealed source tree as the first
argument. No model, user data, uploads or scheduler is needed. Traces count
statements without logging their contents.
"""
from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import closing
import json
import math
import os
from pathlib import Path
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace


def ms(start):
    return (time.perf_counter_ns() - start) / 1e6


def stats(samples):
    times = sorted(samples)
    return dict(n=len(times), p50_ms=round(statistics.median(times), 4),
                p95_ms=round(times[math.ceil(.95 * len(times))-1], 4))


def file_bytes(path):
    names = [path, Path(str(path) + "-wal")]
    return sum(p.stat().st_size for p in names if p.is_file())


async def bench(source: Path, workspace: Path, history: int):
    for key in list(os.environ):
        if key.startswith(("TCODE_", "ANTHROPIC_", "OPENAI_", "LARK_", "FEISHU_")):
            del os.environ[key]
    workspace.mkdir()
    root = str(workspace)
    os.environ.update(TCODE_RESEARCH_ENABLED="true", TCODE_WORKDIR=root, TCODE_CONFIG_ROOT=root,
                      TCODE_RESEARCH_STORE_ROOT=str(workspace / "db"), TCODE_RESEARCH_DECISION_MODE="suggest")
    sys.path.insert(0, str(source))
    start = time.perf_counter_ns()
    from tcode_agent.server import research_api as api
    from tcode_agent.research import ResearchEventStore as Journal, ResearchContinuationStore as Legacy
    from tcode_agent.research.topic_store import ResearchTopicStore as Topics
    from tcode_agent.research.experiment_store import ResearchExperimentStore as Experiments
    assert Path(api.__file__).resolve().is_relative_to(source)
    from tcode_agent.research.schema import SCHEMA_VERSION
    # Infer capabilities from the actual imported snapshot. R4 can already
    # preview decisions, so comparing to it as a v27 baseline is misleading.
    modern = SCHEMA_VERSION >= 28
    version = {27: "R0", 28: "R4", 29: "R8"}.get(SCHEMA_VERSION, f"v{SCHEMA_VERSION}")
    result = dict(version=version, schema=SCHEMA_VERSION, history=history, import_ms=round(ms(start), 4))
    trace, side = Counter(), Counter()

    def count(statement):
        trace[statement.lstrip().split(" ", 1)[0].upper()] += 1

    connect = sqlite3.connect

    def traced_connection(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connection.set_trace_callback(count)
        return connection

    sqlite3.connect = traced_connection

    def audit(event, args):
        if event == "subprocess.Popen" and args[1] == ["git","rev-parse","HEAD"]:
            return  # Existing experiment setup reads a local git identifier.
        if event in ("socket.connect", "subprocess.Popen"):
            side[event] += 1
            raise RuntimeError("Unexpected external call")

    sys.addaudithook(audit)
    owner = dict(tenant_id="org", user_id="demo", workspace_id="lab", workdir=root)
    api._workspace_context = lambda _: SimpleNamespace(**owner)
    api._workspace_path = lambda ctx: ctx.workdir
    pid = "empty"
    db = Path(Journal.db_path(root))

    async def summary():
        return await api.get_research_continuation(pid, None)

    start = time.perf_counter_ns()
    assert not (await summary())["continuation"]
    result.update(cold_read_ms=round(ms(start), 4), cold_db_bytes=file_bytes(db))
    start = time.perf_counter_ns()
    pid = Topics.ensure_project(title="calibration", **owner)[0].research_id
    scope = dict(**owner, research_id=pid)
    h = Experiments.create_hypothesis(**scope, statement="check drift")
    Experiments.set_hypothesis_status(h.hypothesis_id, "approved", **owner)
    exp = Experiments.create_experiment(**scope, title="lab", hypothesis_id=h.hypothesis_id)
    if modern:
        from tcode_agent.research.decision_models import DecisionPreview, PlanDraft, PlanConfirm
        from tcode_agent.research.decision_service import DecisionService
        from tcode_agent.research.decision_store import digest
        from tcode_agent.server.goal_decision import prepare
        service = DecisionService(**scope)
        plan = PlanDraft(experiment_id=exp.experiment_id, hypothesis_revision=1, purpose="核对偏差",
                         observation=dict(metric="漂移", method="instrument", unit="nm", conditions="25°C",
                                          min_repeats=3, threshold=3))
        p = service.preview_plan(plan)
        service.confirm(PlanConfirm(plan=plan, preview_digest=p["preview_digest"], operation_id="plan",
                                    expected_revision=p["revision"]))
        cmd = DecisionPreview(plan_revision=1)

        async def preview():
            return await asyncio.to_thread(service.preview, cmd)
    else:
        Legacy.start(pid, max_runs=2, max_minutes=60, **owner)
    result.update(initialize_ms=round(ms(start), 4), initialized_bytes=file_bytes(db))
    if history:
        start = time.perf_counter_ns()
        if modern:
            body = (await preview())["decision"]
            with service.store.transaction(write=True) as conn:
                policy = service.store.policy(conn)
                for i in range(history):
                    stamp = digest([i, body["input_digest"]])
                    service.store.append_decision(conn, kind="evaluate", body={**body, "input_digest":stamp},
                        input_digest=stamp, rules_version=body["rules_version"], generation=policy["generation"],
                        continuation_id=policy["continuation_id"], round_key="historical", plan_revision=1)
                assert conn.execute("SELECT count(*) FROM research_route_decisions").fetchone()[0] == history
        else:
            # v27 did not own this table. Use the same number of inert archived
            # records of comparable size, without altering any v27-owned row.
            with closing(sqlite3.connect(db)) as conn:
                conn.execute("CREATE TABLE benchmark_archive (sequence INTEGER PRIMARY KEY, body TEXT)")
                conn.executemany("INSERT INTO benchmark_archive VALUES(?,?)", ((i,"x"*2400) for i in range(history)))
                conn.commit()
        result["history_setup_ms"] = round(ms(start), 3)
    result["history_bytes"] = file_bytes(db)-result["initialized_bytes"]

    async def sample(fn):
        for _ in range(12):
            data = await fn()
        trace.clear()
        initial = file_bytes(db)
        samples = []
        for _ in range(220):
            start = time.perf_counter_ns()
            data = await fn()
            samples.append(ms(start))
        sql = dict(trace)
        return dict(**stats(samples), sql_per_call=round(sum(sql.values())/len(samples), 2),
                    writes=sum(sql.get(k,0) for k in ("INSERT","REPLACE","UPDATE","DELETE")),
                    db_growth_bytes=file_bytes(db)-initial,
                    response_bytes=len(json.dumps(data,ensure_ascii=False).encode()), timings_ms=[round(v,5) for v in samples])

    result["summary"] = await sample(summary)
    if modern:
        result["preview"] = await sample(preview)
        assert not result["preview"]["writes"] and not result["summary"]["writes"]
        if SCHEMA_VERSION >= 29:
            from tcode_agent.research import execution, pilot_stats

            async def permissions():
                return await asyncio.to_thread(execution.view, service.store)

            async def audit_log():
                return await asyncio.to_thread(pilot_stats.overview, service.store)

            result["permissions"] = await sample(permissions)
            result["audit"] = await sample(audit_log)
            for reading in (result["permissions"], result["audit"]):
                assert not reading["writes"] and not reading["db_growth_bytes"]
        session = SimpleNamespace(**owner, id="demo", metadata={"research_id":pid})
        goal = dict(id="demo", experiment=dict(research_id=pid, experiment_id=exp.experiment_id))
        result["plan_prompt_chars"] = len(prepare(session, goal).prompt)
        trace.clear()
        assert prepare(session,{}) is None
        os.environ["TCODE_RESEARCH_DECISION_MODE"]="off"
        assert prepare(session,goal) is None
        assert not trace
        result["disabled_extra_sql"] = sum(trace.values())
        result["ordinary_prompt_extra_chars"] = 0
        from tcode_agent.research.versions import check_input_versions
        artifact = workspace / "measured.dat"
        with artifact.open("wb") as output:
            for _ in range(32):
                output.write(b"v" * (1<<20))
        item = check_input_versions([dict(relative_path=artifact.name)],root)
        checks = []
        for _ in range(12):
            start = time.perf_counter_ns()
            assert check_input_versions(item,root) == item
            checks.append(ms(start))
        result["check_32MiB"] = stats(checks)
    assert not side
    result["outbound_connections"] = side["socket.connect"]
    result["spawned_non_git_processes"] = side["subprocess.Popen"]
    return result

def main():
    if len(sys.argv) in (5, 6) and sys.argv[1]=="--sample":
        print(json.dumps(asyncio.run(bench(Path(sys.argv[2]), Path(sys.argv[3]), int(sys.argv[4])))))
        return
    if len(sys.argv)!=3:
        raise SystemExit("Usage: python research_perf.py BASELINE_TREE NEW_OUTPUT.json")
    baseline = Path(sys.argv[1]).resolve()
    current = Path(__file__).resolve().parents[2]
    out = Path(sys.argv[2])
    if out.exists() or current == baseline:
        raise SystemExit("Use a different baseline and a new output file.")
    results = []
    for iteration in range(3):
        for size in (0, 1000):
            pair = {}
            order = (baseline, current) if (iteration + bool(size)) % 2 == 0 else (current, baseline)
            for source in order:
                with tempfile.TemporaryDirectory(prefix="research-perf-") as root:
                    result=subprocess.run([sys.executable,"-B",__file__,"--sample",str(source),
                                           str(Path(root)/"data"),str(size)],
                                          stdout=subprocess.PIPE,text=True,check=True,cwd=root,
                                          env={**os.environ,"HOME":root,"XDG_CONFIG_HOME":root})
                    row = json.loads(result.stdout.strip().splitlines()[-1])
                    row["round"]=iteration+1
                    pair[source] = row
                    print(iteration+1,size,row["version"],"summary p95",row["summary"]["p95_ms"],
                          "preview p95",row.get("preview",{}).get("p95_ms"),flush=True)
            results.extend([pair[baseline], pair[current]])
    out.write_text(json.dumps(results,ensure_ascii=False,indent=2))
    assert all(b["summary"]["p95_ms"] <= max(a["summary"]["p95_ms"]*1.2, a["summary"]["p95_ms"]+20)
               for a,b in zip(results[0::2],results[1::2]))
    print("PASS D05",len(results),"samples x 220, no external requests")


if __name__=="__main__":
    main()
