import asyncio

from tcode_agent.runtime import async_completion
from tcode_agent.runtime import async_watcher
from tcode_agent.session.manager import SessionManager


def test_callbacks_keep_one_event_and_card_when_remote_identity_arrives_late(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TCODE_WORKDIR", str(tmp_path))
    monkeypatch.setenv("TCODE_CONFIG_ROOT", str(tmp_path))
    monkeypatch.setattr(SessionManager, "_loaded", False)
    monkeypatch.setattr(SessionManager, "_sessions", {})
    monkeypatch.setattr(SessionManager, "_lock", None)
    monkeypatch.setattr(async_watcher, "_session_is_running", lambda _: False)

    async def scenario():
        session = await SessionManager.create(workdir=str(tmp_path), agent_name="build")
        original = {"identifier": "LOCAL-original", "message": "Existing result", "status": "completed",
                    "can_continue": True, "result_summary": "Result from original execution",
                    "result_receipt": {"validated": True}}
        args = dict(session_id=session.id, identifier="LOCAL-original", continuation=original,
                    origin_request_id="request-one")
        first = await async_completion.record_completion_event(**args)
        await async_completion.mark_completion_read(event_id=first["id"], session_id=session.id)
        enriched, repeated = await asyncio.gather(
            async_completion.record_completion_event(**args, job_id="remote-original", process_id="process"),
            async_completion.record_completion_event(**{
                **args, "continuation": {"identifier": "LOCAL-original", "status": "completed"},
            }),
        )
        assert enriched["id"] == repeated["id"] == first["id"]
        assert repeated["job_id"] == "remote-original"
        assert repeated["result_receipt"] == original["result_receipt"] and repeated["can_continue"]
        assert repeated["result_summary"] == original["result_summary"]
        statuses = await asyncio.gather(*(
            async_watcher._append_or_queue_continuation(session_id=session.id, continuation=original)
            for _ in range(2)
        ))
        assert sorted(statuses) == ["already_delivered", "delivered"]
        stored = await SessionManager.get(session.id)
        event, = async_completion.session_completion_events(stored)
        assert event["id"] == first["id"] and event["read_at"]
        assert sum(m.presentation == "async_completion" for m in stored.messages) == 1
        other = await async_completion.record_completion_event(**args, job_id="different", process_id="another")
        assert other["id"] != first["id"]
        assert len(async_completion.session_completion_events(await SessionManager.get(session.id))) == 2

    asyncio.run(scenario())
