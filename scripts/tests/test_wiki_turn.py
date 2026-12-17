import asyncio
from types import SimpleNamespace

import pytest

from tcode_agent.server.wiki_turn import WikiTurn, receipt, register, submit_document, turn_jobs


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
    seen = []
    async def queued(job):
        seen.append(job["job_id"])
    token = turn_jobs.set(WikiTurn(tmp_path.resolve(), jobs, queued))
    try:
        async def worker():
            await register(SimpleNamespace(workdir=tmp_path / "other"), {"job_id": "wrong", "status": "queued"}, requested=True)
            job = {"job_id": "right", "status": "queued"}
            await register(SimpleNamespace(workdir=tmp_path), job, requested=True)
            await register(SimpleNamespace(workdir=tmp_path), job, requested=True)
            assert seen == ["right"]
        asyncio.run(worker())
        assert list(jobs) == ["right"]
    finally:
        turn_jobs.reset(token)


def test_disconnect_does_not_drop_or_resubmit_a_queued_job(tmp_path):
    calls = []

    async def disconnected(job):
        calls.append(job["job_id"])
        raise ConnectionError("socket closed")

    async def worker():
        store = SimpleNamespace(workdir=tmp_path)
        scope = WikiTurn(tmp_path.resolve(), {}, disconnected)
        token = turn_jobs.set(scope)
        try:
            job = {"job_id": "queued-once", "status": "queued"}
            await register(store, job, requested=True)
            await register(store, job, requested=True)
            assert scope.jobs == {"queued-once": store}
            assert calls == ["queued-once"]
        finally:
            turn_jobs.reset(token)

    asyncio.run(worker())


def test_single_compile_per_document_and_turn_even_after_completion(tmp_path, monkeypatch):
    from tcode_agent.server import wiki_api

    submitted, notices = {}, []
    store = SimpleNamespace(workdir=tmp_path, get_job=submitted.__getitem__)
    async def schedule(_store, doc, actor, config):
        await asyncio.sleep(0)
        key = str(len(submitted))
        submitted[key] = {"status": "queued", "job_id": key, "payload": {"doc_id": doc}}
        return submitted[key]
    monkeypatch.setattr(wiki_api, "schedule_document_compile", schedule)
    async def notify(job):
        notices.append(job["job_id"])
    async def run():
        for first in ("0", "3"):
            scope = WikiTurn(tmp_path.resolve(), {}, notify)
            token = turn_jobs.set(scope)
            try:
                a, b = await asyncio.gather(
                    submit_document(store, "doc", "user", {}),
                    submit_document(store, "doc", "user", {}, requested=True),
                )
                assert a["job_id"] == b["job_id"] == first
                a["status"] = "completed"
                assert (await submit_document(store, "doc", "user", {}, requested=True))["status"] == "completed"
                assert notices.count(first) == 1
                other = await submit_document(store, "different", "user", {}, requested=True)
                outside = await submit_document(SimpleNamespace(workdir=tmp_path / "other"), "doc", "user", {}, requested=True)
                assert len({first, other["job_id"], outside["job_id"]}) == 3
                assert set(scope.jobs) == {first, other["job_id"]}
            finally:
                turn_jobs.reset(token)
    asyncio.run(run())
    assert len(submitted) == 6


def test_receipt_checks_source_and_terminal_status():
    job = dict(status="completed", payload={"doc_id": "doc"}, result={"proposal_id": "test-id"}, message="问题")
    proposal = dict(status="pending_review", operations=[{"page": {"claims": [{}, {}]}}],
                    trigger_doc_ids=["doc"], validation={"warnings": ["待核对"]})
    store = SimpleNamespace(get_job=lambda _: job, get_proposal=lambda _: proposal)
    run = lambda: asyncio.run(receipt({"j": store}, None, timeout=0))
    summary = run()
    assert all(label in summary for label in ("test-id", "待审核", "2 条结论", "待核对"))
    proposal["review_model"] = {"operations": [{"claim_changes": [{"change_id": "new"}]}]}
    job["result"]["coverage"] = {"incomplete_chunks": 3}
    short = asyncio.run(receipt({"j": store}, None, compact=True))
    assert "有 3 个片段未完成" in short
    assert "1 条结论变更" in short and "1 项审核提示" in short
    assert "test-id" not in short and "待核对" not in short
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


def test_review_target_only_links_a_single_validated_pending_proposal():
    from tcode_agent.server.session_presenter import _public_frontend_message_metadata
    from tcode_agent.server.wiki_turn import finish_turn
    from tcode_agent.types import Message

    pid = "wiki-proposal-" + "a" * 16
    job = dict(status="completed", payload={"doc_id":"sample"}, result={"proposal_id":pid})
    p = dict(status="pending_review", trigger_doc_ids=["sample"], operations=[])
    store = SimpleNamespace(get_job=lambda _: job, get_proposal=lambda _: p)
    targets, states = {}, {}
    summary = asyncio.run(receipt({"j":store}, None, states=states, review_targets=targets))
    reply = asyncio.run(finish_turn(SimpleNamespace(messages=[]), Message("assistant","Initial report"),
        user_message_id="u", summary=summary, states=states, review_targets=targets))
    assert "Wiki 最终回执" in reply.content
    public = lambda: _public_frontend_message_metadata(reply)["wiki_execution"]
    assert public()["proposal_id"] == pid
    reply.metadata["wiki_jobs"]["other"] = "completed"
    targets["other"] = "wiki-proposal-" + "b" * 16
    assert "proposal_id" not in public()
    targets.clear()
    p["status"] = "applied"
    asyncio.run(receipt({"j":store}, None, review_targets=targets))
    assert not targets
    targets["j"] = "../untrusted"
    assert "proposal_id" not in public()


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


def test_public_receipt_only_exposes_its_own_counts_without_grading_the_answer():
    from tcode_agent.server.session_presenter import _public_frontend_message_metadata
    from tcode_agent.types import Message

    states = {"j1": "completed", "j2": "failed", "j3": "cancelled", "j4": "running"}
    reply = Message("assistant", "回执", metadata={"wiki_jobs": states, "internal": "private"})
    assert _public_frontend_message_metadata(reply) == {
        "wiki_execution": {"total": 4, "completed": 1, "failed": 1, "cancelled": 1}
    }
    assert not reply.verification and reply.metadata["wiki_jobs"] == states
    for role, metadata in [
        ("assistant", {"wiki_jobs": {}}),
        ("assistant", {"wiki_jobs": ["completed"]}),
        ("assistant", {"wiki_jobs": states, "goal_stage_result": True}),
        ("user", {"wiki_jobs": states}),
        ("tool", {"wiki_jobs": states}),
    ]:
        assert "wiki_execution" not in _public_frontend_message_metadata(Message(role, "内容", metadata=metadata))


def test_ungraded_reply_has_no_synthetic_score_but_keeps_a_real_zero():
    from tcode_agent.server._shared import _public_outcome_validation

    assert _public_outcome_validation(None) == {}
    assert _public_outcome_validation({}) == {}
    zero = _public_outcome_validation({"verification_status": "PARTIAL", "confidence": 0})
    assert zero["verification_status"] == "PARTIAL"
    assert zero["confidence"] == 0
