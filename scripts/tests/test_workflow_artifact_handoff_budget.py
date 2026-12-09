import json
from types import SimpleNamespace

import pytest

from tcode_agent.server.workflow_runtime import (
    _workflow_context_json_with_budget,
    build_workflow_stage_worker_message,
    workflow_prior_stage_summaries,
)
from tcode_agent.workflow.models import WorkflowCandidate, WorkflowRun, WorkflowStageTemplate, WorkflowTemplate


@pytest.mark.parametrize("hard", [False, True])
def test_workflow_compaction_keeps_committed_artifact_handles(hard):
    def stage(stage_id, status, refs, depends=()):
        return SimpleNamespace(stage_id=stage_id, label=stage_id, status=status, artifact_refs=refs,
                               result_summary="结果摘要" * 400, metadata={"depends_on": list(depends)})

    path = "results/第一阶段的测量.tsv"
    ancestors = [stage(f"prior-{i}", "committed", {}) for i in range(8)]
    ancestors[-1].artifact_refs = {"measurements": path, "other": "results/notes.txt"}
    states = [
        *ancestors,
        stage("not-committed", "running", {"draft": "must-not-reach-worker.txt"}),
        stage("unrelated", "committed", {"other": "unrelated.txt"}),
        stage("worker", "pending", {}, [*(row.stage_id for row in ancestors), "not-committed"]),
    ]
    payload = {
        "run_id": "run", "template_key": "test", "stage": {"stage_id": "worker", "metadata": "a" * (9000 if hard else 5)},
        "input_payload": {"long": "x" * 16_000},
        "prior_stage_summaries": workflow_prior_stage_summaries(SimpleNamespace(stage_states=states), "worker"),
    }
    rendered, compact = _workflow_context_json_with_budget(payload=payload, max_chars=8000)
    assert len(rendered) <= 8000 and json.loads(rendered) == compact
    available = {item["stage_id"]: item["artifact_refs"] for item in compact["prior_stage_summaries"]}
    assert available["prior-7"] == {"measurements": path, "other": "results/notes.txt"}
    assert "not-committed" not in available and "unrelated" not in available
    assert "must-not-reach-worker" not in rendered and "unrelated.txt" not in rendered
    if hard:
        assert compact["omitted_artifact_references"] == 0


def test_hard_budget_reports_omitted_reference_without_cutting_paths():
    payload = {
        "stage": {"stage_id": "worker", "metadata": "a" * 9000},
        "prior_stage_summaries": [
            {"stage_id": "upstream", "artifact_refs": {
                "not_fit": {"uri": "x" * 8000},
                "fit": "results/measurements.tsv",
            }},
        ],
    }
    rendered, compact = _workflow_context_json_with_budget(payload=payload, max_chars=8000)
    assert len(rendered) <= 8000 and json.loads(rendered) == compact
    assert compact["prior_stage_summaries"] == [
        {"stage_id": "upstream", "artifact_refs": {"fit": "results/measurements.tsv"}},
    ]
    assert compact["omitted_artifact_references"] == 1


@pytest.mark.parametrize("hard", [False, True])
def test_worker_prompt_preserves_committed_handles_before_budgeting(monkeypatch, hard):
    budget = 8_000 if hard else 40_000
    for name in ("TCODE_WORKFLOW_STAGE_CONTEXT_MAX_CHARS", "TCODE_WORKFLOW_STAGE_CONTEXT_HARD_CAP_CHARS"):
        monkeypatch.setenv(name, str(budget))
    upstream = [f"prior-{i}" for i in range(19)]
    template = WorkflowTemplate("fixture", "Fixture", "testing", stages=[
        *(WorkflowStageTemplate(stage, stage, "generalist", "agent") for stage in [*upstream, "draft", "unrelated"]),
        WorkflowStageTemplate("worker", "Worker", "generalist", "agent", depends_on=[*upstream, "draft"]),
    ])
    run = WorkflowRun.from_template(run_id="fixture", template=template, session_id="session",
                                    metadata={"template_snapshot": template.to_dict()})
    # Exercise the general text, sequence, map and stage-list limits with real
    # runtime prompt construction. Under a tight cap, omit only the large handle.
    long_path = "results/" + "/".join(["segment" * 12] * 22) + "/measurements.tsv"
    refs = {
        **({"too_large": {"uri": "x" * budget}} if hard else {}),
        **{f"note-{i}": f"results/{i}.txt" for i in range(41)},
        "measurements": {"nested": {"path": long_path}},
        "parts": [f"results/part-{i}.txt" for i in range(18)],
    }
    for state in run.stage_states:
        if state.stage_id in upstream or state.stage_id == "unrelated":
            state.status = "committed"
        if state.stage_id == upstream[-1]:
            state.artifact_refs = dict(refs)
        if state.stage_id in {"draft", "unrelated"}:
            state.artifact_refs = {"secret": "not-for-this-worker.txt"}
    candidate_refs = {"candidate_note": long_path, "parts": refs["parts"]}
    run.candidates = [
        *(WorkflowCandidate(f"before-{i}", upstream[0]) for i in range(18)),
        WorkflowCandidate("with-ref", upstream[-1], artifact_refs={
            **candidate_refs, **({"candidate_too_large": {"uri": "x" * budget}} if hard else {}),
        }),
        WorkflowCandidate("draft-candidate", "draft", artifact_refs=candidate_refs),
        WorkflowCandidate("unrelated-candidate", "unrelated", artifact_refs=candidate_refs),
    ]

    _, prompt = build_workflow_stage_worker_message(run, "worker")
    rendered = prompt.split("Workflow 运行时上下文：\n```json\n", 1)[1].split("\n```", 1)[0]
    context = json.loads(rendered)
    artifacts = {row["stage_id"]: row["artifact_refs"] for row in context["prior_stage_summaries"]}
    assert len(rendered) <= budget
    assert artifacts[upstream[-1]] == {key: value for key, value in refs.items() if key != "too_large"}
    assert "draft" not in artifacts and "unrelated" not in artifacts
    candidates = {row["candidate_id"]: row["artifact_refs"] for row in context["current_candidates"]}
    assert candidates["with-ref"] == candidate_refs
    assert "draft-candidate" not in candidates and "unrelated-candidate" not in candidates
    assert context.get("omitted_artifact_references", 0) == 2 * int(hard)
