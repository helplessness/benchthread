from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event
from unittest.mock import patch

import pytest

from tcode_agent.workflow import WorkflowRunManager, WorkflowStageTemplate, WorkflowTemplate
from tcode_agent.workflow.executor import recover_validating_stage, validate_and_commit_stage, validate_stage_output
from tcode_agent.workflow.manager import WorkflowVersionConflictError


_RESPONSE = 'Public evidence.\n[workflow:candidate]{"candidate_id":"fixture"}[/workflow:candidate]'


def start_run(workdir: Path, stage: WorkflowStageTemplate):
    template = WorkflowTemplate("fixture", "Fixture", "test", stages=[stage])
    run = WorkflowRunManager.create_run_from_template(
        template=template, session_id="fixture-session", workdir=workdir,
    )
    return WorkflowRunManager.mark_stage_running(run.run_id, stage.stage_id, workdir=workdir)


@pytest.mark.parametrize("summary", ["Verified evidence.", ""])
def test_recovery_commits_saved_summary_and_validates_in_original_execution_directory(tmp_path, summary):
    workdir = tmp_path / "workspace"
    execution = tmp_path / "execution"
    workdir.mkdir()
    execution.mkdir()
    (execution / "result.txt").write_text("evidence", encoding="utf-8")
    stage = WorkflowStageTemplate(
        "prepare", "Prepare", "build", "agent",
        validators=[{"type": "files_exist", "names": ["result"]}],
    )
    run = start_run(workdir, stage)
    with patch("tcode_agent.workflow.executor.validate_stage_output", side_effect=InterruptedError):
        with pytest.raises(InterruptedError):
            validate_and_commit_stage(
                run_id=run.run_id, stage=stage, response=_RESPONSE, result_summary=summary,
                artifact_refs={"result": "result.txt"},
                proposals=[{"proposal_type": "candidate", "payload": {"candidate_id": "fixture"}}],
                draft_metadata={"actor": {"name": "fixture-worker"}},
                workdir=str(workdir), validation_workdir=str(execution),
            )

    pending = WorkflowRunManager.get(run.run_id, workdir=workdir)
    assert pending is not None and pending.status == "validating"
    recovered = recover_validating_stage(pending, workdir=str(workdir))
    committed, = recovered.stage_states
    assert committed.status == "committed"
    assert committed.result_summary == summary
    assert committed.artifact_refs == {"result": "result.txt"}
    assert committed.committed_result["actor"] == {"name": "fixture-worker"}
    assert committed.metadata["recovered_validation_transaction"] is True
    assert [event.kind for event in recovered.events].count("stage_validating") == 1
    proposal, = recovered.proposals
    assert proposal.payload == {"candidate_id": "fixture"}
    repeated = recover_validating_stage(pending, workdir=str(workdir))
    assert repeated.version == recovered.version
    assert [item.proposal_id for item in repeated.proposals] == [proposal.proposal_id]


def test_legacy_draft_recovery_filters_only_the_public_summary(tmp_path):
    stage = WorkflowStageTemplate("prepare", "Prepare", "build", "agent", validators=[{"type": "non_empty"}])
    run = start_run(tmp_path, stage)
    pending = WorkflowRunManager.mark_stage_validating(
        run.run_id, stage.stage_id, draft_result={"response": _RESPONSE}, workdir=tmp_path,
    )
    recovered = recover_validating_stage(pending, workdir=str(tmp_path))
    committed, = recovered.stage_states
    assert committed.status == "committed"
    assert committed.result_summary == "Public evidence."
    assert committed.committed_result["response"] == _RESPONSE


def test_recovery_does_not_replace_a_newer_terminated_run(tmp_path):
    stage = WorkflowStageTemplate("prepare", "Prepare", "build", "agent")
    run = start_run(tmp_path, stage)
    pending = WorkflowRunManager.mark_stage_validating(
        run.run_id, stage.stage_id, draft_result={"response": _RESPONSE}, workdir=tmp_path,
    )
    terminated = WorkflowRunManager.terminate(run.run_id, actor="user", reason="stop", workdir=tmp_path)
    with pytest.raises(WorkflowVersionConflictError) as conflict:
        WorkflowRunManager._save(pending, tmp_path, expected_version=pending.version)
    assert conflict.value.actual_version == terminated.version
    current = recover_validating_stage(pending, workdir=str(tmp_path))
    assert current.status == "terminated" and current.version == terminated.version
    assert current.stage_states[0].status == "failed"


def test_concurrent_recovery_commits_one_proposal(tmp_path):
    stage = WorkflowStageTemplate("prepare", "Prepare", "build", "agent", validators=[{"type": "non_empty"}])
    run = start_run(tmp_path, stage)
    pending = WorkflowRunManager.mark_stage_validating(
        run.run_id, stage.stage_id, workdir=tmp_path,
        draft_result={"response": _RESPONSE, "result_summary": "Public evidence.",
                      "proposals": [{"proposal_type": "candidate", "payload": {"candidate_id": "fixture"}}]},
    )
    barrier = Barrier(2, timeout=5)

    def wait_for_other_recovery(*args, **kwargs):
        barrier.wait()
        return validate_stage_output(*args, **kwargs)

    with patch("tcode_agent.workflow.executor.validate_stage_output", wait_for_other_recovery):
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(recover_validating_stage, pending, workdir=str(tmp_path))
            second = pool.submit(recover_validating_stage, pending, workdir=str(tmp_path))
            left, right = first.result(), second.result()
    assert left.version == right.version == pending.version + 1
    assert len(left.proposals) == len(right.proposals) == 1
    assert left.proposals[0].proposal_id == right.proposals[0].proposal_id


def test_original_validation_does_not_overwrite_a_recovered_commit(tmp_path):
    stage = WorkflowStageTemplate("prepare", "Prepare", "build", "agent", validators=[{"type": "non_empty"}])
    run = start_run(tmp_path, stage)
    started, release = Event(), Event()

    def let_recovery_finish_first(*args, **kwargs):
        if not started.is_set():
            started.set()
            assert release.wait(5)
        return validate_stage_output(*args, **kwargs)

    with patch("tcode_agent.workflow.executor.validate_stage_output", let_recovery_finish_first):
        with ThreadPoolExecutor(max_workers=1) as pool:
            original = pool.submit(
                validate_and_commit_stage, run_id=run.run_id, stage=stage, response=_RESPONSE,
                result_summary="Public evidence.", workdir=str(tmp_path),
                proposals=[{"proposal_type": "candidate", "payload": {"candidate_id": "fixture"}}],
            )
            try:
                assert started.wait(5)
                pending = WorkflowRunManager.get(run.run_id, workdir=tmp_path)
                assert pending is not None and pending.status == "validating"
                recovered = recover_validating_stage(pending, workdir=str(tmp_path))
            finally:
                release.set()
            later = original.result()
    assert not later.committed
    assert later.run.version == recovered.version
    assert [item.proposal_id for item in later.run.proposals] == [recovered.proposals[0].proposal_id]


def test_recovery_does_not_hide_an_unrelated_commit_error(tmp_path, monkeypatch):
    stage = WorkflowStageTemplate("prepare", "Prepare", "build", "agent", validators=[{"type": "non_empty"}])
    run = start_run(tmp_path, stage)
    pending = WorkflowRunManager.mark_stage_validating(
        run.run_id, stage.stage_id, workdir=tmp_path, draft_result={"response": _RESPONSE},
    )

    def fail_commit(*args, **kwargs):
        version = WorkflowRunManager.update_status(run.run_id, status="validating", workdir=tmp_path)
        assert version.version > pending.version
        raise ValueError("malformed proposal")

    monkeypatch.setattr(WorkflowRunManager, "mark_stage_committed", fail_commit)
    with pytest.raises(ValueError, match="malformed proposal"):
        recover_validating_stage(pending, workdir=str(tmp_path))


def test_save_reads_existing_record_once_with_version_check(tmp_path, monkeypatch):
    stage = WorkflowStageTemplate("prepare", "Prepare", "build", "agent")
    run = start_run(tmp_path, stage)
    path = WorkflowRunManager._run_path(run.run_id, tmp_path)
    read_text = Path.read_text
    reads = []

    def record_read(target, *args, **kwargs):
        if target == path:
            reads.append(target)
        return read_text(target, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", record_read)
    version = run.version
    saved = WorkflowRunManager._save(run, tmp_path, expected_version=version)
    assert saved.version == version + 1 and reads == [path]
    with pytest.raises(WorkflowVersionConflictError):
        WorkflowRunManager._save(run, tmp_path, expected_version=version)
    assert reads == [path, path]
