"""A provisional chat check never outranks the supervisor in task history."""
from copy import deepcopy
from types import SimpleNamespace as NS

import pytest

from tcode_agent.learning.manager import LearningManager as Manager
from tcode_agent.session.store_sqlite import SessionSQLiteStore
from tcode_agent.types import Message

TURN = {"purpose": "goal_continuation", "internal": True, "goal_id": "task",
        "goal_round_id": "round", "goal_revision": 1, "goal_guidance_version": 0}
PASS = {"verdict": "pass", "verification_status": "VERIFIED", "goal_status": "SATISFIED",
        "confidence": .95, "required_proof_level": "P1", "achieved_proof_level": "P1", "validator": "semantic"}
FAIL = {**PASS, "verdict": "repair", "verification_status": "PARTIAL", "goal_status": "PARTIAL",
        "failed_criteria": ["缺少已要求的交付项"], "achieved_proof_level": "P0"}


def example(tmp_path, monkeypatch, early=PASS, final=PASS):
    store = tmp_path / ".tcode/sessions.sqlite"
    store.parent.mkdir(exist_ok=True)
    store.touch()
    monkeypatch.setattr(SessionSQLiteStore, "db_path", lambda *_: store)
    session = NS(tenant_id="test", user_id="one", workspace_id="case")
    verification = {**early, "contract_id": "v", "contract_version": 1}
    user = Message("user", "检验顺序", id="u", metadata=deepcopy(TURN))
    answer = Message("assistant", "单轮结果", id="a", verification=verification)
    entry = Manager._build_reflection_entry(
        workdir=str(tmp_path), scope_kind="agent", scope_key="build", session_id="s", agent_name="build",
        goal=user.content, toolchain=["read"], source_kind="turn_complete", ttl_days=30,
        final_output=answer.content, messages=[user, answer], final_message=answer, source_session=session,
    )
    assert entry and not entry.success and entry.learning_status == "unknown"
    goal = {"id": "task", "run_ids": ["round"], "validation_message_id": "a",
            "validation": deepcopy(final), "status": "completed"}
    if final == FAIL:
        goal.update(status="needs_input", pause_cause="verification_failed")
    snapshot = {"workdir": str(tmp_path), "metadata": {"goal_mode": goal}, "messages": [
        {"id": "u", "role": "user", "metadata": deepcopy(TURN)},
        {"id": "a", "role": "assistant", "content": answer.content, "verification": verification}]}
    monkeypatch.setattr(SessionSQLiteStore, "get", lambda *args, **kw: snapshot)
    return entry, snapshot, goal


@pytest.mark.parametrize("historical", [False, True])
@pytest.mark.parametrize("early,final,label", [(PASS, FAIL, "failed"), (FAIL, PASS, "success"), (PASS, PASS, "success")])
def test_only_bound_supervisor_can_publish(tmp_path, monkeypatch, historical, early, final, label):
    entry, snapshot, _ = example(tmp_path, monkeypatch, early=early, final=final)
    if historical:
        entry.verification_ref.pop("goal_round")
    original = deepcopy(snapshot)
    Manager._refresh_verifications([entry], str(tmp_path))
    assert entry.learning_status == label and entry.success == (label == "success")
    assert snapshot == original


@pytest.mark.parametrize("mutation", [
    "changed_answer", "signature", "other_message", "other_goal", "later_run", "steering", "version",
    "archived", "missing", "skipped", "review", "waiting", "unavailable", "superseded", "commentary",
    "unbound", "contract", "pending", "incomplete_proof",
])
def test_unsupported_goal_observation_cannot_promote(tmp_path, monkeypatch, mutation):
    entry, snapshot, goal = example(tmp_path, monkeypatch)
    user, answer = snapshot["messages"]
    actions = {
        "changed_answer": lambda: answer.update(content="修改"),
        "signature": lambda: user["metadata"].update(internal=False),
        "other_message": lambda: goal.update(validation_message_id="unknown"),
        "other_goal": lambda: goal.update(id="unrelated"),
        "later_run": lambda: goal["run_ids"].append("other"),
        "steering": lambda: goal.update(guidance_version=2),
        "version": lambda: goal.update(revision=2),
        "archived": lambda: snapshot["metadata"].update(archived_at=200),
        "missing": lambda: snapshot["metadata"].pop("goal_mode"),
        "skipped": lambda: goal["validation"].update(validator="disabled"),
        "review": lambda: goal.update(review_wait_started_at=7),
        "waiting": lambda: goal.update(waiting_questions=True),
        "unavailable": lambda: goal["validation"].update(validator="semantic_unavailable"),
        "superseded": lambda: answer["verification"].update(superseded=True),
        "commentary": lambda: answer.update(presentation="commentary"),
        "unbound": lambda: user["metadata"].clear(),
        "contract": lambda: answer["verification"].update(contract_version=4),
        "pending": lambda: goal.update(status="running"),
        "incomplete_proof": lambda: goal["validation"].update(achieved_proof_level="P0"),
    }
    Manager._refresh_verifications([entry], str(tmp_path))
    assert entry.success
    actions[mutation]()
    Manager._refresh_verifications([entry], str(tmp_path))
    assert not entry.success and entry.learning_status == "unknown"
