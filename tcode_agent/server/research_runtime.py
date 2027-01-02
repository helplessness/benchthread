"""Optional scheduler hook. It spends at most one reservation per account per pass."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
import time
from pathlib import Path
from weakref import WeakValueDictionary

from fastapi import HTTPException

from ..maintenance.runtime import background_allowed
from ..providers.base import ChatMessage
from ..research import follow_review, history_access, history_index, history_jobs
from ..research.analysis_provider import select
from ..research.analysis_work import candidates, check_source, save_result
from ..research.autonomy import ACCOUNT, Blocked, ControlStore, next_check
from ..research.decision_store import digest, uid
from ..research.evidence_witness import for_work
from ..research.history_jobs import HistoryWork
from .research_access import available, validate_project
from .server_discovery import configured
from .state import ServerState

logger = logging.getLogger(__name__)
_UNAVAILABLE = (OSError, LookupError, ValueError, HTTPException, sqlite3.Error)


def _messages(work):
    review = for_work(work)
    return review.messages if review else work.messages()


def _review_comparison(work, review, text, finish):
    """A projection of the two independent answers, without any response text or private labels."""
    truncated = finish in {"length", "max_tokens", "content_filter"}
    answer = review.parse(text, truncated=truncated)
    rule = work.select_check()
    ids = {key: i for i, key in enumerate(review.worlds, 1)}
    expected = sorted(ids[key] for key in rule.remaining)
    observed = None if answer.status == "invalid" else [ids[key] for key in answer.rows]
    available = bool(rule.action and rule.forecast)
    if observed is None:
        status = "truncated" if truncated else "invalid"
    elif sorted(observed) != expected or (answer.status == "answer" and (
            answer.action,answer.forecast)!=(rule.action,rule.forecast)) or (answer.status=="stop" and available):
        status = "disagreed"
    else:
        status = "agreed" if available else "insufficient"
    return {
        "status": status,
        "model_status": answer.status,
        "model_rows": observed,
        "rule_rows": expected,
        "rule_can_predict": available,
        "action_matches": answer.action == rule.action if answer.status == "answer" else None,
        "forecast_matches": answer.forecast == rule.forecast if answer.status == "answer" else None,
    }


def _review_note(work, review, text, finish):
    """Display the model's own witness. The comparison is local and cannot repair a reply."""
    answer = review.parse(text, truncated=finish in {"length", "max_tokens", "content_filter"})
    if answer.status == "invalid":
        return answer.note()
    # Use positions in the recorded question version, without copying free-form
    # explanations, private evidence or any suggested tool instructions.
    numbers = "、".join(str(review.worlds.index(key) + 1) for key in answer.rows)
    witness = f"模型列出的匹配项为解释 {numbers}。" if numbers else "模型未列出匹配项。"
    rule = work.select_check()
    warning = ""
    if set(answer.rows) != set(rule.remaining):
        warning += "模型列出的解释与规则核对结果不同。"
    if answer.status == "stop" and rule.action and rule.forecast:
        # A refusal describes the model's response, not the state of the evidence.
        # Show the disagreement without filling in either of the missing fields.
        return "模型保留判断。" + witness + warning + "按登记条件，规则能同时确定下一步和后续预测。请核实分歧。"
    if answer.status == "answer" and (answer.action, answer.forecast) != (rule.action, rule.forecast):
        warning += "登记条件不支持这组动作和预测，请保留判断。"
    return answer.note() + witness + warning


def _pending(control, now, only=None):
    cfg, revision, _, grants = control.preferences()
    if cfg.frequency == "never" or cfg.paused_until > now:
        return None
    available(control)
    if next_check(cfg, now) != now:
        return None
    pending, history = [], []
    eligibility = None
    for p in cfg.projects:
        if only is not None and (p.workspace_id, p.research_id) not in only:
            continue
        try:
            store, grant = validate_project(control, p, grants, retire_changed=True)
            scanning = False
            if grant.get("history"):
                try:
                    h = history_access.approved(control,cfg,grants,p,grant,now=now,work=True)
                    history_index.reconcile(store,h,control.root,now)
                    if eligibility is None:
                        eligibility = {
                            (item["workspace_id"], item["research_id"]): item["next_check"]
                            for item in control.view(now=now)["project_usage"]
                        }
                    scope = store.scope[2:]
                    model_at = history_access.model_floor(control, scope, eligibility.get(scope))
                    with store.transaction() as snapshot:
                        due = history_index.next_due(snapshot, store, h, now, model_at=model_at)
                        if due is not None and due <= now and history_access.plan_allows(snapshot,store):
                            scanning = True
                            state=history_index.progress(snapshot,store)
                            history.append((state["updated"] if state else 0, store, p, h, model_at))
                except _UNAVAILABLE:
                    pass
            if not scanning and next_check(cfg, now, 0, p) == now:
                follow_review.advance(control, store, now)
            with control.db() as db:
                last = control.last_request(db, store.scope[2:])
                if next_check(cfg, now, last, p) != now:
                    continue
                for work in candidates(store, grant, cfg, now):
                    used = db.execute(f"SELECT 1 FROM research_usage WHERE {ACCOUNT} AND workspace_id=? AND research_id=? "
                                      "AND material=? AND state<>'void'", (*control.owner, *work.scope, work.material)).fetchone()
                    if not used:
                        pending.append((work, p, last))
        except _UNAVAILABLE:
            continue
    if history:
        _, store, project, h, model_at = min(history,key=lambda i:(i[0],i[1].scope))
        try:
            result = history_jobs.available_check(
                control, store, h, now, allow_model=model_at is not None and model_at <= now
            )
            if result:
                if cfg.output_tokens < history_jobs.MIN_OUTPUT_TOKENS:
                    history_jobs.defer(result,now,"output_limit")
                else:
                    pending.append((result,project,history_access.last_attempt(control,result.scope)))
        except Blocked:
            # A permission change can stop a scan. A revoked grant has no cursor to recover.
            logger.debug("当前权限或运行条件已变化，本次历史回顾已停止")
        except _UNAVAILABLE:
            logger.warning("历史回顾本轮未完成，将保留原进度")
    if not pending:
        return None
    try:
        model = select(control.root, cfg, grants.get("model_revision"))
    except _UNAVAILABLE:
        for work,_,_ in pending:
            if isinstance(work,HistoryWork):
                history_jobs.defer(work,now,"model_unavailable")
        raise
    last_error = None
    for work, project, _ in sorted(pending, key=lambda row: (-row[0].priority, row[2], row[0].earliest, row[0].material)):
        quote = None
        request_id = uid("analysis")
        try:
            if isinstance(work,HistoryWork):
                history_jobs.select_request(control,work,request_id,now)
                work, quote = history_jobs.fit(work, model, cfg)
            else:
                check_source(work)
                quote = model.quote(cfg, _messages(work))
            control.reserve(work.scope, request_id=request_id, round_id=digest([work.scope, work.material]),
                            material=work.material, quote=quote, revision=revision, now=now)
            if isinstance(work,HistoryWork):
                history_jobs.mark(work,request_id,"reserved",now)
            return work, project, cfg, model, request_id
        except _UNAVAILABLE as exc:
            if isinstance(work,HistoryWork):
                control.cancel(request_id)
                history_jobs.mark(work,request_id,"waiting",now,str(exc) if isinstance(exc,Blocked) else "unavailable")
            if isinstance(exc, Blocked) and quote is not None:
                control.record_limit(work.scope, revision, str(exc), quote, now)
            last_error = exc
    if last_error:
        raise last_error


def _ready(control, work, project, original, model):
    available(control)
    current, _, _, grants = control.preferences()
    if current != original:
        raise Blocked("settings_changed")
    store, grant = validate_project(control, project, grants, retire_changed=True)
    if isinstance(work,HistoryWork):
        history_jobs.ready(control,work,time.time())
    else:
        if not any(c.revision == work.revision and c.material == work.material
                   for c in candidates(store, grant, current, time.time())):
            raise Blocked("source_changed")
        check_source(work)
    latest = model.revalidate(control.root, current)
    return latest.quote(current, _messages(work))


async def analyze_once(control, *, only=None):
    # Startup, event and timer paths share an account lock. A different user
    # or a delivery/settlement never waits behind this request.
    key=(asyncio.get_running_loop(),control.root,control.owner)
    gate=_analysis_locks.setdefault(key,asyncio.Lock())
    async with gate:
        return await _analyze(control,only=only)


_analysis_locks = WeakValueDictionary()


async def _analyze(control, *, only):
    from ..providers.go import GoProvider
    from ..providers.go_profile import GoRateLimited
    try:
        job = await asyncio.to_thread(_pending, control, time.time(), only)
    except Blocked as exc:
        return str(exc)
    except _UNAVAILABLE:
        return "unavailable"
    if not job:
        return "idle"
    work, project, cfg, model, request_id = job
    provider = None
    sent = False
    try:
        review = for_work(work)
        messages = [ChatMessage(**m) for m in (review.messages if review else work.messages())]
        # Only the pinned model's declared short-response policy may affect this call.
        options = model.history_options(cfg.output_tokens) if review or isinstance(work, HistoryWork) else {}
        model = await asyncio.to_thread(model.bind_request)
        provider = await asyncio.to_thread(model.provider, control.root)
        if isinstance(work,HistoryWork):
            # Record the intention first. The account ledger is the only
            # authority on whether I/O was actually admitted.
            await asyncio.to_thread(history_jobs.mark,work,request_id,"submitted",time.time())
        async def authorize():
            nonlocal sent
            quote = await asyncio.to_thread(_ready, control, work, project, cfg, model)
            await asyncio.to_thread(control.begin, request_id, quote=quote)
            sent = True

        # No project I/O between the send fence and the provider.
        async with asyncio.timeout(120):
            if isinstance(provider, GoProvider):
                response = await provider.research_chat(request_id, authorize, messages=messages,
                                                       max_tokens=cfg.output_tokens, **options)
            else:
                await authorize()
                response = await provider.chat(messages=messages, tools=None, temperature=0,
                                               max_tokens=cfg.output_tokens, allow_protocol_fallback=False, **options)
        tokens, amount = model.settlement(response.usage)
        status = await asyncio.to_thread(control.settle, request_id, tokens=tokens, micros=amount)
    except (asyncio.CancelledError, Exception) as exc:
        # If cancellation interrupted the to_thread boundary, recover() will
        # classify a durable submission whose in-memory flag was never set.
        limited = isinstance(provider, GoProvider) and isinstance(exc, GoRateLimited)
        if limited and sent:
            await asyncio.to_thread(control.reject_go_limit, request_id)
            sent = False
        elif sent:
            await asyncio.to_thread(control.settle, request_id)
        else:
            await asyncio.to_thread(control.cancel, request_id, "go_rate_limit" if limited else "withdrawn")
        if isinstance(work,HistoryWork):
            with contextlib.suppress(*_UNAVAILABLE):
                await asyncio.to_thread(history_jobs.mark,work,request_id,"unknown" if sent else "waiting",
                                        time.time(),"receipt_unknown" if sent else "not_sent")
        if isinstance(exc, asyncio.CancelledError):
            raise
        if limited:
            return "go_rate_limit"
        return "unknown" if sent else (str(exc) if isinstance(exc, Blocked) else "not_sent")
    finally:
        if provider:
            with contextlib.suppress(Exception):
                await provider.close()
    if isinstance(work,HistoryWork):
        try:
            return await asyncio.to_thread(history_jobs.finish,control,work,request_id,model,response,status,time.time())
        except _UNAVAILABLE:
            return "result_withheld"
    if response.content and not response.tool_calls:
        try:
            # Finish accepted accounting even on pause. Never forward results
            # into an archived, deleted, reassigned or superseded project.
            current, revision, _, grants = await asyncio.to_thread(control.preferences)
            if current != cfg or current.paused_until > time.time() or current.frequency=="never":
                return "result_withheld"
            def still_authorized():
                with control.db() as db:
                    return db.execute(f"SELECT 1 FROM research_usage WHERE {ACCOUNT} AND request_id=? AND revision=?",
                                      (*control.owner,request_id,revision)).fetchone() is not None
            if not await asyncio.to_thread(still_authorized):
                return "result_withheld"
            await asyncio.to_thread(validate_project, control, project, grants)
            await asyncio.to_thread(model.revalidate, control.root, current)
            note = response.content
            comparison = None
            if review:
                comparison = _review_comparison(work, review, note, response.finish_reason)
                note = _review_note(work, review, note, response.finish_reason)
            await asyncio.to_thread(save_result, work, request_id, model.ref, note, time.time(), comparison=comparison)
        except _UNAVAILABLE:
            return "result_withheld"
    return status


def _accounts(root):
    # No preferences file, no database creation, auth lookup, model lookup or network traffic.
    path = root / ".tcode" / "research-control.sqlite3"
    if not path.is_file():
        return []
    with ControlStore(root, "scheduler", "scheduler").db() as db:
        watchers = (" UNION SELECT tenant_id,user_id FROM research_wakeups" if db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='research_wakeups'").fetchone() else "")
        return [ControlStore(root, *row) for row in db.execute(
            "SELECT DISTINCT tenant_id,user_id FROM research_preferences WHERE kind IN ('reminder','autonomy')"
            " UNION SELECT tenant_id,user_id FROM research_usage WHERE state IN ('reserved','submitted')"
            " UNION SELECT tenant_id,user_id FROM research_deliveries WHERE state IN ('queued','sending')" + watchers)]


async def _tick_account(control, semaphore):
    async with semaphore:
        await asyncio.to_thread(control.recover, time.time())
        from .research_authority import recover
        from .research_delivery import send_due
        await asyncio.to_thread(recover, control)
        return await asyncio.gather(analyze_once(control), send_due(control), return_exceptions=True)


async def tick():
    if not background_allowed() or configured():
        return []
    try:
        accounts = await asyncio.to_thread(_accounts, Path(ServerState.get_workdir()))
        limit = asyncio.Semaphore(3)
        rows = await asyncio.gather(*(_tick_account(account, limit) for account in accounts), return_exceptions=True)
        for row in rows:
            if isinstance(row, BaseException) or any(isinstance(item, BaseException) for item in row):
                logger.warning("科研后台暂不可用，保留原请求编号，等待下一次检查")
        return rows
    # Keep the optional research tick isolated from ordinary scheduled
    # tasks. Exception text may contain private paths or provider details.
    except Exception:  # noqa: BLE001
        logger.warning("科研设置暂不可读，本轮不启动新请求")
        return []
