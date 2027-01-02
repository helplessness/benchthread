"""R2–R4 acceptance with real HTTP routes, independent SQLite workspaces and no dispatcher."""
from types import SimpleNamespace

import pytest

from test_goal_research import env as env, lab as lab
from test_research_continuation import make_project
from tcode_agent.research.decision_service import DecisionService
from tcode_agent.research.experiment_store import ResearchExperimentStore as Exp

RULE = dict(metric="漂移量", unit="nm", method="仪器03", conditions="25°C", min_repeats=3, threshold=3)


def ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def study(station, *, alternative=True, rule=RULE, frozen=None):
    opts = station.opts
    if frozen:
        p, h = frozen.research_id, frozen.hypothesis_id
        e = frozen
    else:
        p, h = make_project(opts)
        e = Exp.create_experiment(research_id=p, title="校准", hypothesis_id=h, **opts)
    plan = dict(purpose="校准后漂移是否达标", experiment_id=e.experiment_id, hypothesis_revision=1, observation=rule)
    if alternative:
        alt = Exp.create_hypothesis(**opts, research_id=p, statement="H2", test_plan="核对采样时段分布")
        Exp.set_hypothesis_status(alt.hypothesis_id, "approved", **opts)
        plan.update(alternative_id=alt.hypothesis_id, alternative_revision=1, missed="BRANCH")
    return SimpleNamespace(p=p, h=h, opts=opts, e=e, plan=plan, path="/api/research/projects/" + p,
                           api=station.api, service=DecisionService(**opts, research_id=p))


def confirm(s):
    url = s.path + "/research-plans/"
    preview = ok(s.api.post(url + "preview", json=s.plan))
    request = dict(operation_id="plan-1", expected_revision=preview["revision"],
                   preview_digest=preview["preview_digest"], plan=s.plan)
    result = ok(s.api.post(url + "confirm", json=request))
    assert ok(s.api.post(url + "confirm", json=request)) == result
    return result


def batch(s, name, values, *, role="observation", version=1, baseline_id="", **fields):
    data = dict(RULE, request_id="reading-" + name, label=name, kind="measurement", values=values)
    data.pop("threshold")
    data.update(fields)
    return dict(operation_id="submit-" + name, expected_revision=version, kind="batch", source=name,
                experiment_id=s.e.experiment_id, role=role, baseline_id=baseline_id, batch=data)


def save(s, request):
    return ok(s.api.post(s.path + "/decision-inputs", json=request))["input_id"]


def record(s, ids, revision=1, op="record", **extra):
    request = dict(plan_revision=1, input_ids=ids, **extra)
    url = s.path + "/route-decisions"
    preview = ok(s.api.post(url + "/preview", json=request))
    result = ok(s.api.post(url, json=dict(request, expected_revision=revision, operation_id=op,
                                           preview_digest=preview["preview_digest"])))
    assert result["decision"]["action"] == preview["decision"]["action"]
    return result["decision"]


def test_B04_B10_correct_and_withdraw_frozen_inputs(lab, monkeypatch):
    monkeypatch.setenv("TCODE_RESEARCH_DECISION_MODE", "suggest")
    s = study(lab, frozen=lab.frozen)
    confirm(s)
    original = Exp.get_experiment(s.e.experiment_id, **s.opts)
    b0 = save(s, batch(s, "B0", [9, 10, 11], role="baseline"))
    b1 = save(s, batch(s, "B1", [3, 4, 5], baseline_id=b0))
    b2 = save(s, batch(s, "B2", [1, 2, 3], baseline_id=b1))
    b3 = save(s, batch(s, "B3", [3, 3, 3]))
    old = record(s, [b2])
    assert old["action"] == "VERIFY"
    correction = dict(batch(s, "corrected", [9, 8, 9], role="baseline", version=2),
                      supersedes_id=b0, reason="reset")
    result = ok(s.api.post(s.path + "/decision-inputs", json=correction))
    assert result["invalidated"] == [old["decision_id"]]
    assert {i["input_id"] for i in s.service.inputs()["items"] if i["stale"]} == {b0, b1, b2}
    assert s.service.decisions(decision_id=old["decision_id"])["action"] == "VERIFY"
    assert s.service.decisions()["items"][0]["action"] == "REVIEW"
    assert s.api.post(s.path + "/decision-inputs", json=dict(correction, operation_id="other",
                                                              expected_revision=3)).status_code == 409
    assert s.api.post(s.path + "/route-decisions/" + old["decision_id"] + "/review",
                      json=dict(operation_id="accept", expected_revision=1, input_digest=old["input_digest"],
                                action="accept")).status_code == 409
    save(s, dict(operation_id="remove", kind="withdraw", expected_revision=3, source="remove",
                 supersedes_id=result["input_id"], reason="wrong", experiment_id=s.e.experiment_id))
    assert Exp.get_experiment(s.e.experiment_id, **s.opts) == original and not s.service.inputs(input_id=b3)["stale"]
    with pytest.raises(ValueError):
        Exp.save_goal_record(s.e.experiment_id, research_id=s.p, record={"id": "bad"}, **s.opts)
