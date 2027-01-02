"""R5 local workflow and consent, with isolated users, real HTTP and persisted stages."""

import json
from pathlib import Path

import pytest

from test_research_decision import RULE, batch, confirm, ok, record, save
from test_research_runtime import lab_account as lab_account
from tcode_agent.research import execution
from tcode_agent.research.continuation_store import ResearchContinuationStore as Continuation
from tcode_agent.research.decision_store import DecisionStore
from tcode_agent.research.experiment_store import ResearchExperimentStore as Exp
from tcode_agent.workflow.manager import WorkflowRunManager as Runs


def seed(s, *, branch=False, independent=True, max_runs=2, frozen=True, import_goal=None, **fields):
    s.path, s.p = s.url, s.project
    s.store = DecisionStore(**s.opts, research_id=s.p)
    s.execution = s.url + "/execution"
    s.h = Exp.create_hypothesis(**s.opts, research_id=s.p, statement="校准消除漂移").hypothesis_id
    Exp.set_hypothesis_status(s.h, "approved", **s.opts)
    s.e = Exp.create_experiment(**s.opts, research_id=s.p, title="仪器校准", hypothesis_id=s.h, **fields)
    s.plan = dict(
        purpose="校准后漂移是否达标",
        experiment_id=s.e.experiment_id,
        hypothesis_revision=1,
        observation=RULE,
        limits=dict(max_runs=max_runs),
    )
    if branch:
        s.alt = Exp.create_hypothesis(**s.opts, research_id=s.p, statement="分时偏差").hypothesis_id
        Exp.set_hypothesis_status(s.alt, "approved", **s.opts)
        s.plan.update(alternative_id=s.alt, alternative_revision=1, missed="BRANCH")
    confirm(s)
    base = save(s, batch(s, "baseline", [9, 10, 11], role="baseline"))
    s.obs = save(s, batch(s, "obs", [10, 11, 12] if branch else [1, 2, 3], baseline_id=base))
    if import_goal:
        imported = import_goal(s)
    if frozen:
        Exp.update_experiment(s.e.experiment_id, status="completed", decision="inconclusive", **s.opts)
    s.ids = [s.obs]
    if import_goal:
        s.ids.append(imported)
    elif independent:
        item = batch(s, "check", [1.5, 2, 3], role="independent")
        item["independent"] = True
        if branch:
            item = batch(s, "times", [1, 6, 14], role="sampling_times", metric="采样时段", unit="h")
        s.ids.append(save(s, item))
    s.decision = record(s, s.ids)
    return s


def view(s):
    return ok(s.api.get(s.execution))


def latest(s):
    result = view(s)
    assert result["offers"], result
    return result["offers"][0]


def decide(row, action="approve", key=None):
    return dict(
        action=action,
        expected_revision=row["revision"],
        offer_id=row["offer_id"],
        binding=row["binding"],
        operation_id=key or "act-" + action,
    )


def send(s, action="approve", *, row=None, key=None):
    return ok(s.api.post(s.execution + "/actions", json=decide(row or latest(s), action, key)))


def assert_once(s):
    row = latest(s)
    assert row["state"] == "settled", row
    assert row["result"]["actual"] == execution.COST
    wf = Runs.get(row["run_id"], workdir=s.folder)
    assert wf.status == "completed" and wf.stage_states[0].attempt == 1
    assert [e.kind for e in wf.events].count("stage_started") == 1
    assert len(list((s.folder / ".tcode/workflow/runs").glob("wf-study-*.json"))) == 1
    experiments = Exp.list_experiments(s.p, **s.opts)
    assert len(experiments) == 2 and experiments[-1].workflow_run_id == wf.run_id
    assert experiments[-1].frozen_at and experiments[-1].status == "completed"
    report = Path(experiments[-1].execution_workdir) / "review.json"
    assert json.loads(report.read_bytes())["results"] == row["result"]["results"]
    assert Continuation.get(s.p, **s.opts).runs_started == 1
    return wf


def assert_never(s):
    with s.store.transaction() as db:
        assert not db.execute(
            "SELECT 1 FROM research_continuation_ops WHERE kind='dispatch' AND "
            "json_extract(response_ref,'$.accepted_at') IS NOT NULL"
        ).fetchall()
    for file in (s.folder / ".tcode/workflow/runs").glob("wf-study-*.json"):
        assert not any(e["kind"] == "stage_started" for e in json.loads(file.read_bytes()).get("events", []))


def test_E02_E04_E05_read_and_review_are_not_consent(lab_account):
    s = seed(lab_account)
    original = latest(s)
    root = "/api/research/notices"
    notice = ok(s.api.get(root + "/" + original["notice_id"]))
    assert notice["pending"] and notice["original_channel"] == "research_execution"
    ok(
        s.api.post(
            root + "/" + original["notice_id"] + "/actions",
            json=dict(version=notice["version"], expected_revision=0, action="read", operation_id="read"),
        )
    )
    ok(s.api.post(root + "/read-all", json=dict(watermark=notice["watermark"], operation_id="all")))
    assert ok(s.api.get(root))["pending_actions"] == [original["offer_id"]]
    for action in ["defer", "reopen", "reject"]:
        send(s, action)
        assert_never(s)
    failed = s.api.post(s.execution + "/actions", json=decide(original))
    assert failed.status_code == 409
    d = s.decision
    ok(
        s.api.post(
            s.url + "/route-decisions/" + d["decision_id"] + "/review",
            json=dict(
                action="accept",
                expected_revision=d["revision"],
                input_digest=d["input_digest"],
                operation_id="accept",
            ),
        )
    )
    assert_never(s)
    assert latest(s)["decision_id"] != d["decision_id"]
    send(s, "withdraw")
    assert_never(s)


class Crash(BaseException):
    pass


@pytest.mark.parametrize("cancel", [False, True])
def test_C05_C07_E05_restart_between_user_consent_and_allocation(lab_account, monkeypatch, cancel):
    from tcode_agent.server import research_authority

    s = seed(lab_account)
    offer = latest(s)
    cmd = execution.ExecutionChoice(**decide(offer))
    control = research_authority.account_for(s.store)

    def crash(*args, **kwargs):
        raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(Continuation, "advance", crash)
        with pytest.raises(Crash):
            execution.respond(s.store, cmd)
    assert latest(s)["state"] == "approved"
    assert len(Exp.list_experiments(s.p, **s.opts)) == 1
    if cancel:
        send(s, "withdraw")
    # No response reached the old window. Replaying its command is an audit
    # lookup only, with no authority to undo a later withdrawal.
    replay = send(s, row=offer)
    assert replay["offer_id"] == offer["offer_id"]
    for _ in range(2):
        research_authority.recover(control)
        assert send(s, row=offer) == replay
    if cancel:
        assert latest(s)["state"] == "withdrawn"
        assert_never(s)
    else:
        assert_once(s)
