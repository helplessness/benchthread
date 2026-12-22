"""Concurrent workflow completion and chat updates."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from tcode_agent.file_lock import StateLockBusy
from tcode_agent.server import workflow_api as api


def test_late_delivery_cannot_replace_questions_or_reopen_completed_stage(tmp_path, monkeypatch):
    from tcode_agent.session.events import SessionEventStore
    from tcode_agent.types import Message

    owner = {"tenant_id": "team", "user_id": "user", "workspace_id": "desk"}
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    monkeypatch.setattr(api.SessionManager, "_loaded", True)
    monkeypatch.setattr(api.SessionManager, "_sessions", {})
    monkeypatch.setattr(api.ServerState, "agents", {})

    async def check():
        session = await api.SessionManager.create(workdir=str(tmp_path), **owner)
        run = SimpleNamespace(session_id=session.id, run_id="wf-test", status="completed", metadata=owner)
        first = session.add_message("user", "执行原计划")
        agent = SimpleNamespace(messages=[first])
        api.ServerState.agents[session.id] = agent
        deliver = api._upsert_workflow_parent_assistant_message
        key = api._workflow_status_message_id(run)
        message = await deliver(run, "已提交", message_id=key, presentation="workflow_narration")
        assert [m.id for m in session.messages] == [first.id, key]
        assert [m.id for m in agent.messages] == [first.id, key]
        bundle = {"raw_validation": {"validator": "disabled"}}
        await api._persist_workflow_completion_outcome(run, message, bundle)
        original = dict(session.metadata["last_turn"])
        assert original["user_message_id"] == first.id
        assert original["assistant_message_id"] == key
        turn = session.metadata["active_turn"] = {"turn_id": "turn-question"}
        question = session.add_message("user", "询问此节点")
        agent.messages.extend([question, Message(role="assistant", id="answer", content="答复")])
        session.display_messages = list(session.messages)
        retry = api.SessionManager.mutate
        attempts = 0

        async def busy_once(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise StateLockBusy()
            return await retry(*args, **kwargs)

        monkeypatch.setattr(api.SessionManager, "mutate", busy_once)
        final = await deliver(run, "最终结果", message_id=key, presentation="workflow_narration")
        assert attempts == 2
        assert final.created_at == message.created_at
        assert [m.id for m in session.messages] == [first.id, key, question.id]
        assert [m.id for m in agent.messages] == [first.id, key, question.id, "answer"]
        assert api.SessionManager.visible_messages(session)[1].content == "最终结果"
        await api._persist_workflow_completion_outcome(run, final, {"raw_validation": {"advisory": True}})
        assert session.metadata["active_turn"] == turn
        assert session.metadata["last_turn"] == original
        assert len(SessionEventStore.list_by_type(session.id, "turn.state")) == 1
        # A lock conflict while computing the main-chat status is presentation only.
        monkeypatch.setattr(api, "_workflow_run_narration_text", lambda *_a, **_kw: "报告")
        monkeypatch.setattr(api, "_workflow_completion_outcome_bundle", AsyncMock(side_effect=StateLockBusy()))
        monkeypatch.setattr(api, "_send_workflow_assistant_message_locked", AsyncMock(side_effect=StateLockBusy()))
        assert not await api._send_workflow_main_tab_message(run)
        assert run.status == "completed"

    asyncio.run(check())
