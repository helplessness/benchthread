import asyncio
from types import SimpleNamespace

import pytest

from tcode_agent.server.wiki_turn import receipt, register, turn_jobs


@pytest.mark.parametrize("cancel_owner", [True, False])
def test_plugin_refresh_survives_cancelled_wiki_waiter(tmp_path, cancel_owner):
    from tcode_agent.plugins.manager import PluginManager

    async def exercise():
        manager = PluginManager(str(tmp_path))
        started, release = asyncio.Event(), asyncio.Event()
        async def shared_load():
            started.set()
            await release.wait()
        manager._ensure_task = asyncio.create_task(shared_load())
        await started.wait()
        first, second = [asyncio.create_task(manager.ensure_configured_plugins_loaded()) for _ in range(2)]
        await asyncio.sleep(0)
        cancelled, other = (first, second) if cancel_owner else (second, first)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        assert not manager._ensure_task.done()
        release.set()
        await other
    asyncio.run(exercise())


def test_chat_receipt_scoped_to_turn_and_workspace(tmp_path):
    jobs = {}
    token = turn_jobs.set((tmp_path.resolve(), jobs))
    try:
        async def worker():
            register(SimpleNamespace(workdir=tmp_path / "other"), {"job_id": "wrong"}, requested=True)
            register(SimpleNamespace(workdir=tmp_path), {"job_id": "right"}, requested=True)
        asyncio.run(worker())
        assert list(jobs) == ["right"]
    finally:
        turn_jobs.reset(token)


def test_receipt_checks_source_and_terminal_status():
    job = dict(status="completed", payload={"doc_id": "doc"}, result={"proposal_id": "test-id"}, message="问题")
    proposal = dict(status="pending_review", operations=[{"page": {"claims": [{}, {}]}}],
                    trigger_doc_ids=["doc"], validation={"warnings": ["待核对"]})
    store = SimpleNamespace(get_job=lambda _: job, get_proposal=lambda _: proposal)
    run = lambda: asyncio.run(receipt({"j": store}, None, timeout=0))
    summary = run()
    assert all(label in summary for label in ("test-id", "待审核", "2 条结论", "待核对"))
    proposal["trigger_doc_ids"] = ["another"]
    with pytest.raises(ValueError):
        run()
    for status in ("cancelled", "failed", "running"):
        job["status"] = status
        assert "test-id" not in run()


def test_user_cancel_propagates():
    async def stop(job):
        raise asyncio.CancelledError
    store = SimpleNamespace(get_job=lambda _: dict(status="running", payload={"doc_id": "doc"}))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(receipt({"j": store}, stop))


def test_chat_terminal_outcomes():
    from tcode_agent.server.wiki_turn import outcome
    assert outcome({"job":"completed"})=="completed"
    assert outcome({"job":"running"})=="partial"
    assert outcome({"a":"completed","b":"failed"})=="partial"
    assert outcome({"job":"cancelled"})=="failed"


@pytest.mark.parametrize("prior,wiki,expected", [
    ("completed", "completed", "completed"),
    ("partial", "completed", "partial"),
    ("blocked", "completed", "blocked"),
    ("failed", "completed", "failed"),
    ("completed", "failed", "partial"),
    ("completed", "running", "partial"),
])
def test_mixed_turn_preserves_answer_and_persisted_validation(prior, wiki, expected):
    from unittest.mock import AsyncMock
    from tcode_agent.server.wiki_turn import finish_turn
    from tcode_agent.types import Message

    user = Message("user", "整理 Wiki，给我摘要并导出表格", id="u")
    validation = {"verification_status": "VERIFIED" if prior == "completed" else "PARTIAL",
                  "contract_id": "proof-1"}
    answer = Message("assistant", "D23 的摘要，提案 P53；任务 J123。", id="a",
                     research_grounding={"sources": ["D23"]}, verification=dict(validation),
                     metadata={"model": "local"})
    persist = AsyncMock()
    agent = SimpleNamespace(
        messages=[user, answer], _last_outcome_status=prior, _last_outcome_validation=validation,
        _engine=SimpleNamespace(_persist_turn_state=persist),
        _existing_session=SimpleNamespace(metadata={"last_turn": {
            "turn_id": "t", "user_message_id": "u", "extra": {"proof_pack": {"id": "proof-1"}},
        }}),
    )
    args = dict(user_message_id="u", summary="论文 `D23` · 提案 `P53`。", states={"J123": wiki})
    final = asyncio.run(finish_turn(agent, answer, **args))
    assert agent.messages == [user, final] and final.id == "a"
    assert final.content.startswith("D23 的摘要") and final.content.endswith(args["summary"])
    assert final.metadata["model"] == "local" and final.research_grounding["sources"] == ["D23"]
    assert persist.call_args.kwargs["state"] == agent._last_outcome_status == expected
    extra = persist.call_args.kwargs["extra"]
    assert extra["outcome_validation"]["contract_id"] == extra["proof_pack"]["id"]
    if expected != "completed":
        assert final.verification["verification_status"] != "VERIFIED"
    assert asyncio.run(finish_turn(agent, final, **args)).content.count(args["summary"]) == 1


def test_receipt_after_resume_keeps_validation_without_in_memory_outcome():
    from unittest.mock import AsyncMock
    from tcode_agent.server.wiki_turn import finish_turn
    from tcode_agent.types import Message

    user = Message("user", "整理资料", id="u")
    previous = {"verification_status": "VERIFIED", "contract_id": "saved"}
    persist = AsyncMock()
    agent = SimpleNamespace(
        messages=[user], _engine=SimpleNamespace(_persist_turn_state=persist),
        _existing_session=SimpleNamespace(metadata={"last_turn": {
            "turn_id": "t", "user_message_id": "u", "state": "completed",
            "extra": {"outcome_validation": previous},
        }}),
    )
    asyncio.run(finish_turn(agent, Message("assistant", "已整理摘要"), user_message_id="u",
                            summary="仍在后台运行", states={"j": "running"}))
    saved = persist.call_args.kwargs["extra"]["outcome_validation"]
    assert saved["contract_id"] == "saved" and saved["verification_status"] == "PARTIAL"
    assert previous["verification_status"] == "VERIFIED"


def test_receipt_only_branch_preserves_tool_message():
    from tcode_agent.server.wiki_turn import finish_turn
    from tcode_agent.types import Message

    tool = Message("tool", "background job", id="job")
    agent = SimpleNamespace(messages=[tool])
    reply = asyncio.run(finish_turn(agent, tool, user_message_id="u", summary="仍在后台运行", states={"j":"running"}))
    assert agent.messages == [tool, reply] and reply.role == "assistant"
    assert agent._last_outcome_status == "partial"
    assert reply.metadata["completion_source"] == "wiki_receipt"
