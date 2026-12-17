"""End-to-end store checks for one-shot delegated publication, without a network."""
import asyncio
from contextlib import closing

import pytest
from fastapi import HTTPException

from tcode_agent.evidence.store import EvidenceStore, build_evidence_record
from tcode_agent.server import wiki_review as review
from tcode_agent.server.paper_wiki_loader import paper_wiki_module


@pytest.fixture
def store(tmp_path, monkeypatch):
    async def judge(store, batch, **kwargs):
        return [{"id": row["id"], "risk": "low", "reason": "有依据"} for row in batch], {"model":"stub", "tokens":2}
    monkeypatch.setattr(review, "judge", judge)
    return paper_wiki_module().PaperWikiStore(library_root=tmp_path / "library", workdir=str(tmp_path))


def stage(store, *, n=4, existing=None):
    claims = []
    for i in range(n):
        text = f"条目第 {i} 卷的索引使用纸本记录。"
        eid = f"ref:{i}"
        EvidenceStore.add(build_evidence_record(evidence_id=eid, content=text, defer_embedding=True),
                          workdir=str(store.workdir))
        claims.append({"statement": text, "claim_id": f"ref-{i}", "origin": "paper_library",
                       "scope": {"entity_type": "method"}, "evidence_ids": [eid],
                       "evidence_links": [{"relation": "supports", "evidence_id": eid}]})
    page = {**(existing or {"title":"卷册", "page_type":"method", "canonical_key":"method:catalog"}),
            "claims": claims, "content":"未审核正文", "summary":"未审核摘要", "aliases":["不该自动增加的别名"]}
    return store.stage_proposal(operations=[{"type":"upsert_page","page":page}],
                                trigger_kind="paper_ingest", trigger_doc_ids=["doc"], created_by="owner")


async def run(store, proposal, shared=lambda _:False, **extra):
    pid = proposal["proposal_id"]
    args = {"action": "delegate", "publish": True, "hash": proposal["proposal_hash"], **extra}
    job = await review.start(store, pid, "owner", args, shared=shared)
    task = review.TASKS[str(store.root), pid][1]
    await asyncio.gather(task, return_exceptions=True)
    return store.get_job(job["job_id"])


def test_real_commits_and_one_undo(store, monkeypatch):
    p = stage(store)
    publish = store.approve_and_apply_proposal
    progress = []

    def inspect(*args, **kwargs):
        pid = publish(*args, **kwargs)
        live = store.get_job(kwargs["publication"].job)["result"]["live"]
        progress.append((live["published"], live["remaining"], len(store.get_page(pid[0])["claims"])))
        return pid
    monkeypatch.setattr(store, "approve_and_apply_proposal", inspect)
    job = asyncio.run(run(store, p))
    assert job["status"] == "completed", job
    assert progress == [(1,3,1),(2,2,2),(3,1,3),(4,0,4)]
    assert job["result"]["published"] == 4
    assert not store.list_proposals(status="pending_review")["proposals"]
    page, = store.list_pages()["pages"]
    assert page["aliases"] == [] and not page["summary"]
    assert "未审核" not in store.get_page(page["page_id"])["content"]
    store.undo_review_batch(p["proposal_id"], actor="owner", expected_approval=job["result"]["approval_hash"],
                            shared=lambda _:False)
    assert store.get_page(page["page_id"])["status"] == "archived"


def test_append_preserves_body_and_undo_restores_all_prior_fields(store):
    existing = store.save_page({"title":"卷册", "page_type":"method", "canonical_key":"method:catalog",
                                "content":"我的正文","aliases":["旧名"],"summary":"原始摘要"}, actor="owner")
    p = stage(store, existing=existing)
    done = asyncio.run(run(store,p))
    assert done["result"]["published"] == 4, done
    page = store.get_page(existing["page_id"])
    assert (page["content"], page["summary"], page["aliases"]) == ("我的正文","原始摘要",["旧名"])
    assert len(page["claims"]) == 4
    store.undo_review_batch(p["proposal_id"], actor="owner", expected_approval=done["result"]["approval_hash"],
                            shared=lambda _:False)
    before = store.get_page(page["page_id"])
    assert not before["claims"] and before["status"] == "canonical" and before["content"] == "我的正文"


def test_holds_without_backlog(store,monkeypatch):
    p = stage(store)

    async def mixed(store, batch, **kwargs):
        return [{"id":row["id"],"risk":risk,"reason":"核验"}
                for row,risk in zip(batch, ["medium","high","low","medium"])], {"model":"stub","tokens":1}
    monkeypatch.setattr(review, "judge", mixed)
    job = asyncio.run(run(store,p))
    result = job["result"]
    assert (result["published"], result["held"], result["remaining"]) == (1,3,0)
    assert not store.list_proposals(status="pending_review")["proposals"]
    held = store.get_proposal(result["remaining_proposal_id"])
    assert held["status"] == "deferred" and held["review_model"]["change_count"] == 3
    assert set(held["hold_reasons"]) == {"ref-0","ref-1","ref-3"}
    page, = store.list_pages()["pages"]
    assert [c["claim_id"] for c in store.get_page(page["page_id"])["claims"]] == ["ref-2"]


def test_shared_and_manual_workspaces_fail_closed(store):
    p = stage(store)
    for extra in ({"publish":False},{"publish":1},{"operation_index":0},{"auto":True},{"force":True}):
        with pytest.raises(HTTPException):
            asyncio.run(run(store,p,**extra))
    review.write(store,review.POLICY,{"mode":"manual","types":[]})
    with pytest.raises(HTTPException):
        asyncio.run(run(store,p))
    review.write(store,review.POLICY,review.DEFAULT_POLICY)
    job=asyncio.run(run(store,p,shared=lambda page:page["page_type"]=="method"))
    assert job["result"]["published"]==0 and job["result"]["held"]==4
    assert not store.list_pages()["pages"]
    assert store.get_proposal(p["proposal_id"])["status"]=="deferred"


def test_stop_does_not_outlive_receipt_or_double_write(store,monkeypatch):
    p=stage(store)
    publish=store.approve_and_apply_proposal
    calls=[]
    async def stop():
        loop=asyncio.get_running_loop()
        def one(*args,**kwargs):
            page=publish(*args,**kwargs)
            calls.append(page[0])
            if len(calls)==1:
                loop.call_soon_threadsafe(review.cancel,store,p["proposal_id"])
            return page
        monkeypatch.setattr(store,"approve_and_apply_proposal",one)
        job=await run(store,p)
        assert job["result"]["stopped"] and job["result"]["published"]==1
        assert len(store.get_page(calls[0])["claims"])==1
        pending=store.get_proposal(job["result"]["remaining_proposal_id"])
        assert pending["review_model"]["change_count"]==3
        assert (await run(store,pending))["result"]["published"]==3
        assert len(store.get_page(calls[0])["claims"])==4
    asyncio.run(stop())


def test_reconcile_after_process_loss_seals_exact_commits(store, monkeypatch):
    p = stage(store)
    job = store.create_job(job_type="wiki_review", payload={"delegated":True,"owner_pid":12345,
                          "owner_host":review.socket.gethostname(),"proposal_id":p["proposal_id"]})
    jid = job["job_id"]
    store.update_job(jid, status="running", progress=0)
    b = store.delegated_publication(p, jid, "owner", review.DEFAULT_POLICY, lambda page:False)
    b.begin()
    for c in p["review_model"]["operations"][0]["claim_changes"][:2]:
        b.publish(0,c)
    def missing(*args):
        raise ProcessLookupError()
    monkeypatch.setattr(review.os,"kill",missing)
    done=review.reconcile(store,store.get_job(jid))
    assert done["status"]=="failed" and done["result"]["published"]==2
    assert len(store.list_proposals(status="pending_review")["proposals"])==1
    assert review.reconcile(store,done)==done
    assert store.get_proposal(done["result"]["remaining_proposal_id"])["review_model"]["change_count"]==2
    assert store.get_proposal(p["proposal_id"])["status"]=="applied"


def test_retracted_after_review_cannot_be_published(store, monkeypatch):
    p = stage(store)
    original = store.delegated_publication
    def invalidate(*args):
        EvidenceStore.set_status("ref:1", "retracted", actor="owner", workdir=str(store.workdir))
        return original(*args)
    monkeypatch.setattr(store, "delegated_publication", invalidate)
    result = asyncio.run(run(store,p))["result"]
    assert result["published"]==3 and result["held"]==1
    page, = store.list_pages()["pages"]
    assert "ref:1" not in store.get_page(page["page_id"])["evidence_ids"]


def test_authority_revocation_stops_without_losing_receipt(store, monkeypatch):
    p = stage(store)
    original = store.approve_and_apply_proposal
    def revoke(*args, **kwargs):
        pid = original(*args, **kwargs)
        review.write(store, review.POLICY, {"mode":"manual","types":[]})
        return pid
    monkeypatch.setattr(store, "approve_and_apply_proposal", revoke)
    done = asyncio.run(run(store,p))
    assert done["status"] == "failed" and done["result"]["published"] == 1
    assert done["result"]["remaining"] == 3
    assert store.get_proposal(done["result"]["remaining_proposal_id"])["status"] == "pending_review"


def test_second_click_reuses_job(store):
    p = stage(store)
    async def check():
        pid = p["proposal_id"]
        args = {"action":"delegate","publish":True,"hash":p["proposal_hash"]}
        jobs=await asyncio.gather(*(review.start(store,pid,"owner",args,shared=lambda _:False) for _ in range(2)))
        assert jobs[0]["job_id"] == jobs[1]["job_id"]
        await review.TASKS[str(store.root),pid][1]
        assert store.get_job(jobs[0]["job_id"])["result"]["published"]==4
    asyncio.run(check())


def test_retry_only_missing_reviews(store, monkeypatch):
    p = stage(store, n=2)
    calls = []
    judge = review.judge

    async def sporadic(store, batch):
        calls.append(batch[0]["id"])
        if len(calls) < 3:
            return [], {"model": "stub", "tokens": 1}
        return await judge(store, batch)

    monkeypatch.setattr(review, "REVIEW_BATCH", 1)
    monkeypatch.setattr(review, "judge", sporadic)
    result = asyncio.run(run(store, p))
    assert result["status"] == "completed" and result["result"]["published"] == 2
    assert result["result"]["calls"] == len(calls) == 4
    assert calls[0] == calls[1] == calls[3] != calls[2]


def test_missing_responses_are_not_editorial_rejections(store, monkeypatch):
    p = stage(store)
    attempts = []

    async def unavailable(store, batch):
        attempts.append(len(batch))
        return [], {"model": "stub", "tokens": 0}

    monkeypatch.setattr(review, "judge", unavailable)
    job = asyncio.run(run(store, p))
    assert job["status"] == "failed" and "已保留进度" in job["message"]
    assert attempts == [4] * 4
    assert store.get_proposal(p["proposal_id"])["status"] == "pending_review"
    assert not store.list_pages()["pages"]


def test_rollback_excludes_uncommitted_claim_from_receipt(store, monkeypatch):
    p = stage(store)
    event = store._event
    count = 0

    def fail_second(db, kind, *args, **kwargs):
        nonlocal count
        if kind == "review_claim_published":
            count += 1
            if count == 2:
                raise OSError("simulated write failure")
        return event(db, kind, *args, **kwargs)

    monkeypatch.setattr(store, "_event", fail_second)
    done = asyncio.run(run(store, p))
    assert done["status"] == "failed"
    result = done["result"]
    assert result["published"] == 1 and result["remaining"] == 3
    with closing(store._connect()) as db:
        assert db.execute("SELECT count(*) FROM claims").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM events WHERE event_type='review_claim_published'").fetchone()[0] == 1
    rest = store.get_proposal(result["remaining_proposal_id"])
    assert rest["status"] == "pending_review" and rest["review_model"]["change_count"] == 3


@pytest.mark.parametrize("outcome", ["ok", "length", "invalid", "timeout"])
def test_source_checks_record_failed_and_successful_requests_without_text(store, monkeypatch, outcome):
    import json
    from types import SimpleNamespace
    from tcode_agent import providers
    from tcode_agent.providers.openai import OpenAIProvider
    from tcode_agent.runtime.model_calls import background_model_calls

    class BoundedProvider(OpenAIProvider):
        def __init__(self):
            self._model = "deepseek-v4-flash"

        async def chat(self, messages, **options):
            assert not options["tools"] and not options["allow_protocol_fallback"]
            assert options["extra_body"] == {"thinking": {"type": "disabled"}}
            assert options["api_mode"] == "chat" and options["response_format"] == {"type": "json_object"}
            if outcome == "timeout":
                raise TimeoutError("private message")
            return SimpleNamespace(content="private" if outcome == "invalid" else '{"reason":"private"}',
                                   usage={"total_tokens": 344}, tool_calls=[], reported_model="served",
                                   finish_reason="length" if outcome == "length" else "stop")

        async def close(self):
            pass

    monkeypatch.setattr(providers, "create_provider", lambda **kw: BoundedProvider())
    with background_model_calls(store.state_root, "one"):
        request = review._review_json(store, "private instruction", {"text": "private input"}, 800)
        if outcome == "ok":
            assert asyncio.run(request)["_tokens"] == 344
        else:
            with pytest.raises(TimeoutError if outcome == "timeout" else ValueError):
                asyncio.run(request)
    log = (store.state_root / "model_calls.jsonl").read_text()
    assert "private" not in log
    start, end = map(json.loads, log.splitlines())
    assert start["status"] == "requested" and start["job_id"] == "one"
    assert end["status"] == ("completed" if outcome == "ok" else "failed")
    assert end["call_id"] == start["call_id"] and end["stage"] == "wiki_verification"
    if outcome == "length":
        assert end["finish_reason"] == "length" and end["usage"]["total_tokens"] == 344


def test_follow_revised_proposal_has_one_worker_and_can_be_stopped(store):
    p = stage(store)
    pid = p["proposal_id"]
    child = "new-draft"
    key = str(store.root), child
    job = store.create_job(job_type="wiki_review", payload={"proposal_id": pid, "delegated": True})
    jid = job["job_id"]

    async def check():
        ready = asyncio.Event()

        async def worker():
            review.follow_draft(store, pid, child, jid)
            ready.set()
            await asyncio.Event().wait()

        parent = str(store.root), pid
        review.track(review.TASKS, parent, store, jid, worker())
        await asyncio.wait_for(ready.wait(), 2)
        assert review.TASKS[key] == review.TASKS[parent]
        assert store.get_job(jid)["result"]["proposal_id"] == child
        running = review.TASKS[key][1]
        assert review.cancel(store, child, jid)["stopping"]
        await asyncio.gather(running, return_exceptions=True)
        assert key not in review.TASKS and parent not in review.TASKS

    asyncio.run(check())


@pytest.mark.parametrize("defer_target", [True, False])
def test_only_resolve_relations_to_published_targets(store, defer_target):
    ops = []
    for i, title in enumerate(["索引", "目录"]):
        text = "索引指向目录。" if not i else "目录收录纸质出版物。"
        eid = f"catalog:{i}"
        EvidenceStore.add(build_evidence_record(evidence_id=eid, content=text, defer_embedding=True),
                          workdir=str(store.workdir))
        scope = {"entity_type": "method", "source_doc_id": "doc", "source_quote": text}
        if not i:
            scope.update(schema="tcode.wiki-relation/v1", predicate="指向", target_canonical_key="method:1",
                         target_name="目录", target_type="method")
        claim = {"claim_id": f"claim-{i}", "statement": text, "scope": scope, "origin": "paper_library",
                 "evidence_ids": [eid], "evidence_links": [{"evidence_id": eid, "relation": "supports"}]}
        ops.append({"type": "upsert_page", "page": {"title": title, "canonical_key": f"method:{i}",
                    "page_type": "method", "_sync_relations": True, "source_doc_ids": ["doc"], "claims": [claim]}})
    p = store.stage_proposal(operations=ops, trigger_kind="paper_ingest", trigger_doc_ids=["doc"], created_by="owner")
    job = asyncio.run(run(store, p, shared=lambda page: defer_target and page["title"] == "目录"))
    assert job["status"] == "completed" and job["result"]["published"] == (1 if defer_target else 2), job
    with closing(store._connect()) as db:
        row, = db.execute("SELECT target_page_id FROM entity_relations")
        if defer_target:
            assert row[0] is None
        else:
            assert row[0] == db.execute("SELECT page_id FROM pages WHERE canonical_key='method:1'").fetchone()[0]


@pytest.mark.parametrize("disconnect", [False,True])
def test_correction_forks_and_reviews_without_publishing_ambiguous_rows(store, monkeypatch, disconnect):
    from scripts.tests.wiki_materials_fixture import TABLE, seed_materials

    p = seed_materials(store)
    judge = review.judge
    requests = []

    async def answer(store, batch, *, attribution=False):
        if not attribution:
            return await judge(store, batch)
        requests.append(batch)
        if disconnect and len(requests) == 1:
            raise ConnectionError("transient")
        return {"index": -1, "reason": "缺少明确归属", "corrections": [
            {"id": row["id"], "metric": "电导率", "unit": "S/m", "condition": "310 K",
             "value": "18", "error": "", "quote": TABLE.splitlines()[4]}
            for row in batch["measurements"] if row["issue"]]}

    monkeypatch.setattr(review, "judge", answer)
    job = asyncio.run(run(store, p))
    assert job["status"] == "completed", job
    result = job["result"]
    assert result["fixed"] == 1 and result["failed_groups"] == 0
    if disconnect:
        assert requests[0] == requests[1]
    assert result["proposal_id"] != p["proposal_id"]
    assert store.get_proposal(p["proposal_id"])["status"] == "superseded"
    assert result["published"] > 0 and result["published"] + result["held"] == result["total"]
    pending = store.get_proposal(result["remaining_proposal_id"])
    assert pending["status"] == "deferred"
    edits = [c["after"] for op in pending["review_model"]["operations"] for c in op["claim_changes"]
             if (c.get("after") or {}).get("scope", {}).get("reviewed_edit")]
    assert len(edits) == 1
    assert edits[0]["scope"]["attribution_pending"] and edits[0]["scope"]["metrics"][0]["value"] == 18
    assert (str(store.root), result["proposal_id"]) not in review.TASKS


@pytest.fixture
def held(store, monkeypatch):
    async def mixed(store, batch, **kwargs):
        return [{"id":s["id"],"risk":"medium" if i else "low","reason":"信息需要核实"}
                for i,s in enumerate(batch)], {"model":"stub","tokens":1}
    with monkeypatch.context() as setup:
        setup.setattr(review, "judge", mixed)
        first = asyncio.run(run(store,stage(store)))
    assert first["status"]=="completed", first
    return store.get_proposal(first["result"]["remaining_proposal_id"])


def decide(store, p, action, **args):
    return store.review_remainder(p["proposal_id"], "owner", {
        "action": action, "hash": p["proposal_hash"], "version": p["disposition"]["version"], **args
    }, shared=lambda _:False)


def test_removal_is_versioned_reversible_and_does_not_touch_public_content(store, held):
    pid = held["proposal_id"]
    pg = held["operations"][0]["page"]["page_id"]
    original = store.get_page(pg)
    ids = [c["change_id"] for c in held["review_model"]["operations"][0]["claim_changes"]]
    assert len(ids) == 3
    def latest():
        return store.get_proposal(pid)
    assert decide(store, held, "ignore",change_id=ids[0])["ignored"] == ids[:1]
    with pytest.raises(paper_wiki_module().WikiConflictError):
        decide(store, held, "clear",count=3)
    assert decide(store,latest(),"clear",count=2)["ignored"] == sorted(ids)
    assert not store.list_proposals(status="pending_review")["count"]
    assert decide(store,latest(),"undo_clear")["ignored"] == ids[:1]
    assert decide(store,latest(),"clear",count=2)["ignored"] == sorted(ids)
    assert decide(store,latest(),"restore",change_id=ids[1])["ignored"] == sorted([ids[0],ids[2]])
    assert decide(store,latest(),"restore_all",count=2)["ignored"] == []
    assert store.get_page(pg) == original
    assert EvidenceStore.get_many(["ref:1"],workdir=str(store.workdir))


def test_adopt_one_undo_only_this_one(store, held):
    cid = held["review_model"]["operations"][0]["claim_changes"][0]["change_id"]
    result = decide(store,held,"adopt",change_id=cid,statement="本卷的目录为纸本。",publish=True)
    page = store.get_page(result["page_id"])
    assert len(page["claims"]) == 2
    adopted = next(c for c in page["claims"] if c["claim_id"]=="ref-1")
    assert adopted["statement"]=="本卷的目录为纸本。" and adopted["evidence_ids"]==["ref:1"]
    assert "未审核正文" not in page["content"]
    assert not store.list_proposals(status="pending_review")["count"]
    assert store.get_proposal(held["proposal_id"])["disposition"]["accepted"]=={cid:result["proposal_id"]}
    store.undo_review_batch(result["proposal_id"],actor="owner",expected_approval=result["approval_hash"],shared=lambda _:False)
    assert len(store.get_page(result["page_id"])["claims"])==1
    assert not store.get_proposal(held["proposal_id"])["disposition"]["accepted"]


def test_recheck_is_delta_only_after_an_intervening_edit(store, held, monkeypatch):
    pid = held["proposal_id"]
    pg = held["operations"][0]["page"]["page_id"]
    page = store.get_page(pg)
    store.save_page({**page,"summary":"后来补充的摘要"},actor="owner",expected_revision=page["revision"])
    cid = held["review_model"]["operations"][0]["claim_changes"][0]["change_id"]
    info = decide(store,held,"ignore",change_id=cid)
    seen = []
    original = review.judge
    async def inspect(store, batch, **kwargs):
        assert not store.list_proposals(status="pending_review")["count"]
        seen.extend([row["id"] for row in batch])
        return await original(store, batch, **kwargs)
    monkeypatch.setattr(review,"judge",inspect)
    job = asyncio.run(run(store,held,action="retry_held",count=2,version=info["version"]))
    assert job["status"]=="completed",job
    assert job["result"]["published"] == 2 and job["result"]["held"] == 0
    assert len(seen)==2
    page=store.get_page(pg)
    assert page["summary"]=="后来补充的摘要"
    assert {c["claim_id"] for c in page["claims"]}=={"ref-0","ref-2","ref-3"}
    info=store.get_proposal(pid)["disposition"]
    assert info["ignored"]==[cid] and len(info["accepted"])==2
    assert not store.list_proposals(status="pending_review")["count"]



def test_stopped_retry_skips_known_votes_and_never_writes_twice(store, held, monkeypatch):
    from tcode_agent.server import wiki_verification
    pid = held["proposal_id"]
    monkeypatch.setattr(wiki_verification, "_model", lambda _: ["fixture","stub"])
    monkeypatch.setattr(review, "REVIEW_BATCH", 1)
    calls = []
    original = review.judge

    async def pause_after_first(store, batch, **kwargs):
        calls.append(batch[0]["id"])
        if len(calls) == 2:
            with pytest.raises(paper_wiki_module().WikiConflictError):
                decide(store, held, "clear", count=3)
            raise asyncio.CancelledError()
        return await original(store, batch, **kwargs)

    monkeypatch.setattr(review, "judge", pause_after_first)
    stopped = asyncio.run(run(store, held, action="retry_held", count=3, version=""))
    assert stopped["result"]["stopped"]
    assert not store.get_proposal(pid)["disposition"]["accepted"]
    job = asyncio.run(run(store, held, action="retry_held", count=3, version=""))
    assert job["status"] == "completed" and job["result"]["published"] == 3
    assert job["result"]["cached"] == 1 and len(calls) == 4 and len(set(calls)) == 3
    with pytest.raises(HTTPException) as changed:
        asyncio.run(run(store, held, action="retry_held", count=3, version=""))
    assert changed.value.status_code == 409
    assert len(calls) == 4


def test_adopt_rechecks_evidence_shared_scope_and_target_revision(store, held):
    cid = held["review_model"]["operations"][0]["claim_changes"][0]["change_id"]
    pg = held["operations"][0]["page"]["page_id"]
    initial = store.get_page(pg)
    errors = paper_wiki_module()
    args = {"change_id":cid, "publish":True, "statement":"已核对目录"}
    with pytest.raises(errors.WikiConflictError):
        decide(store, held, "adopt", **args, target={"page_id":pg,"revision":0})
    with pytest.raises(errors.WikiValidationError):
        store.review_remainder(held["proposal_id"], "owner", {
            **args,"hash":held["proposal_hash"],"action":"adopt","version":""
        }, shared=lambda _:True)
    EvidenceStore.set_status("ref:1", "retracted", actor="owner", workdir=str(store.workdir))
    with pytest.raises(errors.WikiValidationError):
        decide(store, held, "adopt", **args)
    assert store.get_page(pg) == initial
    assert store.get_proposal(held["proposal_id"])["disposition"]["version"] == ""
    assert store.list_proposals(status="rechecking")["count"] == 0


def test_first_manual_append_can_create_a_page_and_later_appends_reuse_it(store, monkeypatch):
    async def all_uncertain(store, batch, **kwargs):
        return [{"id":s["id"], "risk":"medium","reason":"信息需要核实"}
                for s in batch], {"model":"stub","tokens":1}

    with monkeypatch.context() as m:
        m.setattr(review, "judge", all_uncertain)
        outcome = asyncio.run(run(store,stage(store)))["result"]
    assert outcome["published"] == 0 and outcome["held"] == 4
    pid = outcome["remaining_proposal_id"]
    page_ids = set()
    for index in range(2):
        p = store.get_proposal(pid)
        change = p["review_model"]["operations"][0]["claim_changes"][index]
        result = decide(store, p, "adopt", change_id=change["change_id"], statement=change["after"]["statement"], publish=True)
        page_ids.add(result["page_id"])
    assert len(page_ids) == 1
    p = store.get_proposal(pid)
    job = asyncio.run(run(store, p, action="retry_held", count=2, version=p["disposition"]["version"]))
    assert job["result"]["published"] == 2
    assert len(store.get_page(page_ids.pop())["claims"]) == 4
    assert len(store.get_proposal(pid)["disposition"]["accepted"]) == 4


@pytest.mark.parametrize("use_alternative", [False, True])
def test_owner_can_adopt_one_disputed_version_without_affecting_another(store, use_alternative):
    from copy import deepcopy
    from scripts.tests.test_wiki_source_review import doc_claim, stage as stage_paper

    original = doc_claim(store, "Original index.", "item-1")
    stage_paper(store, original)
    changed = deepcopy(original)
    changed["page"]["claims"][0]["statement"] = "Revised index."
    p = stage_paper(store, changed)
    job = asyncio.run(run(store,p))
    assert job["result"]["published"] == 0
    rem = store.get_proposal(job["result"]["remaining_proposal_id"])
    choice = rem["source_review"]["conflicts"][0]["alternatives"][0]
    change = rem["review_model"]["operations"][0]["claim_changes"][0]
    key = choice["id"] if use_alternative else "current"
    text = choice["claim"]["statement"] if use_alternative else change["after"]["statement"]
    with pytest.raises(paper_wiki_module().WikiValidationError):
        decide(store, rem, "adopt", publish=True, change_id=change["change_id"], statement=text)
    accepted = decide(store, rem, "adopt", change_id=change["change_id"], statement=text, choice=key, publish=True)
    claim, = store.get_page(accepted["page_id"])["claims"]
    assert claim["statement"] == text
    assert store.list_proposals(status="deferred")["proposals"][0]["unaccepted"]["count"] == 0


def test_single_measurement_correction_and_destination_are_atomic(store, monkeypatch):
    from scripts.tests.wiki_materials_fixture import TABLE, seed_materials

    p = seed_materials(store)
    judge = review.judge

    async def no_suggestion(store, batch, *, attribution=False):
        if attribution:
            return {"index": -1, "reason": "归属不明", "corrections": []}
        return await judge(store, batch)
    monkeypatch.setattr(review, "judge", no_suggestion)
    job = asyncio.run(run(store, p))
    held = store.get_proposal(job["result"]["remaining_proposal_id"])
    change = next(c for op in held["review_model"]["operations"] for c in op["claim_changes"]
                  if (c.get("after") or {}).get("scope",{}).get("verification_issue"))
    choices = asyncio.run(review.measurement_action(store, held["proposal_id"], "owner", {
        "mode":"options", "hash":held["proposal_hash"]
    }))["options"]
    assert choices and all("page_id" in o["target"] and o["page_type"]=="material" for o in choices)
    target = next(o["target"] for o in choices if o["title"]=="薄膜样品")
    fix = dict(value="18", metric="电导率", condition="310 K", unit="S/m", error="", quote=TABLE.splitlines()[4])
    args = dict(change_id=change["change_id"],target=target,publish=True)
    with pytest.raises(paper_wiki_module().WikiValidationError):
        decide(store,held,"adopt",correction={**fix,"value":"98"},**args)
    assert not store.get_page(target["page_id"])["claims"]
    reply = decide(store,held,"adopt",correction=fix,**args)
    assert reply["page_id"] == target["page_id"]
    added, = store.get_page(reply["page_id"])["claims"]
    assert added["scope"]["metrics"][0]["value"] == 18
    assert not added["scope"]["attribution_pending"]


def test_recheck_does_not_count_identical_published_content_as_a_new_write(store, monkeypatch):
    p = stage(store, n=1)
    async def uncertain(store, batch, **kwargs):
        return [{"id":s["id"],"risk":"medium","reason":"待核对"} for s in batch], {"model":"stub","tokens":1}

    with monkeypatch.context() as m:
        m.setattr(review,"judge",uncertain)
        job=asyncio.run(run(store,p))
    assert job["result"]["held"] == 1
    held = store.get_proposal(job["result"]["remaining_proposal_id"])
    page = {**p["operations"][0]["page"], "summary":"已手动确认"}
    page["claims"] = [dict(c,claim_id="manual-copy") for c in page["claims"]]
    store.save_page(page,actor="owner")
    initial, = store.list_pages()["pages"]
    job = asyncio.run(run(store,held,action="retry_held",count=1,version=""))
    assert job["status"] == "completed",job
    assert job["result"]["unchanged"] and job["result"]["published"] == 0
    assert store.list_proposals(status="deferred")["proposals"][0]["unaccepted"]["count"] == 0
    assert store.get_page(initial["page_id"])["revision"] == initial["revision"]
