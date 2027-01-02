"""Typed, one-shot question offers. No plan, invented experiment or reusable scope."""

from __future__ import annotations

import asyncio
import json
import time

from ..server import research_authority as authority
from ..server import research_counter as counter
from ..session.store_sqlite import SessionSQLiteStore
from . import execution as ex
from . import analysis_methods, followups, history_access, history_index, question_inputs
from .decision_schema import SCOPE_WHERE
from .decision_store import (
    Conflict,
    digest,
    insert,
    prior,
    receipt,
    require_version,
    uid,
)
from .history_sources import Reader
from .models import canonical_json, utc_now_iso
from .schema import schema_version

KIND = "question_check"
JOBS = "research_job_links"
ACTIVE = "state NOT IN ('settled','cancelled','failed','void')"
PENDING = """generation=0 AND plan_revision=0 AND json_extract(specification,'$.kind')='question_check'
             AND state IN ('pending','deferred','approved')"""
WINDOW = 24 * 3600
REVIEW_CHANGED = "核对依据已更新，请重新查看范围"


def active(db, s):
    if schema_version(db) >= 32:
        return s.one(db, JOBS, ACTIVE, required=False)


def expiry(db, s):
    if schema_version(db) >= 32:
        return db.execute(
            f"SELECT min(json_extract(specification,'$.expires')) FROM {ex.OFFERS} "
            f"WHERE {SCOPE_WHERE} AND {PENDING}",
            s.scope,
        ).fetchone()[0]


def retire_analysis(db, s, *, qid=""):
    """Invalidate only unused R23 consent. Preserve the link and any outstanding settlement."""
    if schema_version(db) < 34:
        return
    for offer in db.execute(
        f"SELECT * FROM {ex.OFFERS} WHERE {SCOPE_WHERE} AND {PENDING} "
        "AND json_type(specification,'$.analysis')='object'", s.scope
    ).fetchall():
        if qid and json.loads(offer["specification"])["question_id"] != qid:
            continue
        link = s.one(db, JOBS, "offer_id=?", offer["offer_id"], required=False)
        if link and link["state"] not in {"approved", "reserved", "accepted"}:
            continue
        ex.transition(db, s, dict(offer), "withdrawn", REVIEW_CHANGED)


def close(db, s, *, qid="", generation=None, expired_at=None, superseded=False):
    if schema_version(db) < 32:
        return
    for row in db.execute(
        f"SELECT * FROM {ex.OFFERS} WHERE {SCOPE_WHERE} AND {PENDING}", s.scope
    ).fetchall():
        spec = json.loads(row["specification"])
        if (
            qid
            and spec["question_id"] != qid
            or generation
            and spec["access"] != generation
        ):
            continue
        if expired_at is not None and spec["expires"] > expired_at:
            continue
        reason = "等待确认已到期" if expired_at is not None else "跟踪或授权范围已变更"
        if superseded:
            # An approved job belongs to the dispatch/reconciliation path, which
            # checks the current inputs before sending and handles late receipts.
            if row["state"] == "approved":
                continue
            reason = "核对依据已更新，原申请不再适用"
        ex.transition(db, s, dict(row), "withdrawn", reason)


def expire(s, now=None):
    now = time.time() if now is None else now
    with s.transaction() as db:
        due = expiry(db, s)
    if due is not None and due <= now:
        with s.transaction(write=True) as db:
            close(db, s, expired_at=now)


def _context(s, sources):
    from ..server.server_discovery import configured

    if configured():
        raise PermissionError("命名站点不开放本机研究计算")
    messages = [
        src
        for src in sources
        if src.role == "intent" and src.domain == "chat" and not src.derived
    ]
    if not messages:
        raise Conflict("缺少有权使用的原科研会话，请先在原会话核对")
    loc = messages[0].locator
    item = SessionSQLiteStore.get(
        loc["sid"],
        workdir=str(authority.account_for(s).root),
        **dict(zip(counter.NAMES, s.scope)),
    )
    meta = (item or {}).get("metadata") or {}
    if (
        meta.get("mode") != "research"
        or meta.get("research_id") != s.research_id
        or meta.get("site_id")
        or meta.get("site_origin")
        or meta.get("read_only")
        or not any(
            m.get("id") == loc["mid"] and m.get("role") == "user"
            for m in item["messages"]
        )
    ):
        raise PermissionError("本次检查未关联可用的原科研会话")
    return {
        "sid": loc["sid"],
        "mid": loc["mid"],
        "agent": str(meta.get("agent") or item.get("agent") or "build"),
    }


def inputs(db, s, qid, now, *, selection="", submitted=False, passive=False):
    if schema_version(db) < 32 or not followups.enabled(15):
        raise Conflict("当前服务不开放问题计算")
    q = s.question(db, qid)
    follow = followups.get(db, s, qid)
    if (
        not follow
        or not follow["finding_id"]
        or follow["state"] != "active"
        or follow["content_revision"] != q["content_revision"]
        or q["tracking_state"] != "tracking"
        or json.loads(follow["rule"])["kind"] != "composition"
        or not history_access.plan_allows(db, s)
    ):
        raise Conflict("当前问题不需要这项计算或已暂停")
    result = json.loads(follow["result"])
    extended = bool(json.loads(follow["rule"]).get("inquiry") and analysis_methods.enabled(db))
    if (not extended and result.get("reason") != "missing") or (follow["dirty"] and not submitted):
        raise Conflict("尚在核对已有材料，或已具备可用明细")
    h = followups.authority(s, follow, work=True, now=now)
    state = history_index.progress(db, s)
    if (
        not state
        or state["generation"] != h["generation"]
        or state["phase"] not in ("compare", "idle")
    ):
        raise Conflict("请等当前材料核对完成")
    baseline = json.loads(follow["baseline"])
    root = authority.account_for(s).root
    # A result may have arrived between the last successful scan and consent.
    # Do not authorize (or store) another computation from an obsolete view.
    # Passive display only verifies the references, never scans the corpus.
    if not passive:
        try:
            history_index.require_current(db, s, h, root)
        except Conflict as exc:
            raise Conflict("材料刚有更新，请等核对完成后再确认") from exc
    with Reader(db, s, h, root, now, background=True) as reader:
        original = reader.verify(baseline["refs"])
        review = None
        method = None
        if json.loads(follow["rule"]).get("inquiry"):
            from .inquiry import guard
            run = guard(reader, follow)
            if extended:
                method = analysis_methods.propose(db, s, run, original, result, now=now, h=h)
            if method:
                from .question_results import verified
                if not submitted and verified(db, s, follow, analysis=True):
                    raise Conflict("已有获准且核验通过的同题结果")
                review = method[1]
            else:
                review = guard(reader, follow, decision=True, existing=submitted)
        if not method and result.get("reason") != "missing":
            raise Conflict("已有可复用的读数，暂不重复计算")
        files, choices = question_inputs.choose(db, s, original, selection, analysis=bool(method))
    session = _context(s, original)
    pref = ex.preference(db, s)
    if pref["mode"] == "suggest":
        raise PermissionError("当前只提供建议，不执行计算")
    permission = authority.binding(s)
    identity = {
        "kind": KIND,
        "question_id": qid,
        "question_revision": q["revision"],
        "follow_revision": follow["revision"],
        "access": h["generation"],
        "prediction": baseline["prediction"],
        "decision_id": follow["decision_id"],
        "judgment": follow["last_digest"],
        "permission": permission,
        "permission_revision": pref["revision"],
        "session": digest(session),
        "local_policy": counter.local_policy(s, session, analysis_methods.TOOL if method else counter.TOOL),
        "subject": digest(s.scope),
        "site": "local",
        "selection": selection,
        "inputs": files,
        "input_digest": digest(files),
        "write_scope": "question_group_counts",
        "check": "composition/1",
        "action": "count_once",
        **({"review": review} if review else {}),
    }
    if method and not choices:
        design = analysis_methods.freeze(method[0], original, files)
        identity.update(analysis=design, check=method[0], write_scope="question_analysis",
                        action="analyze_once")
    return identity, session, choices


def revalidate(db, s, spec, now, *, submitted=False, passive=False):
    if not submitted and spec["expires"] <= now:
        raise Conflict("本次批准已过期，未执行")
    current, ctx, choices = inputs(
        db,
        s,
        spec["question_id"],
        now,
        selection=spec["selection"],
        submitted=submitted,
        passive=passive,
    )
    changed = {k for k, v in current.items() if spec.get(k) != v}
    if ("analysis" in current) != ("analysis" in spec) or "analysis" in changed:
        raise Conflict("程序、环境、参数或适用条件已改变，请重新确认")
    if choices or changed & {"input_digest", "inputs", "selection"}:
        raise Conflict("预测表版本或读取范围已变化，请重新核对")
    if changed & {
        "permission",
        "access",
        "permission_revision",
        "local_policy",
        "session",
    }:
        raise Conflict("课题、会话或工具权限已变化，请重新核对")
    if changed:
        raise Conflict("问题或判断已变化，请重新核对")
    if not counter.free_limits(spec["target"].get("limits")):
        raise Conflict("费用或资源上限已变化，请重新核对")
    contract = analysis_methods if "analysis" in spec else counter
    if "analysis" in spec:
        analysis_methods.verify_plan(spec)
    if (
        spec["target"].get("tool") != contract.TOOL
        or spec["target"].get("server") != counter.SERVER
        or spec["target"].get("output") != contract.CONTRACT
        or spec["target"].get("defaults") != contract.DEFAULTS
    ):
        raise Conflict("目标、参数或结果格式已变化，请重新核对")
    return ctx


def _describe(s, session, spec):
    payload = counter.arguments(spec, spec["request_key"])
    try:
        return asyncio.run(counter.describe(s, session, payload))
    except (PermissionError, ValueError):
        raise
    except Exception as exc:
        raise Conflict("本机工具暂时不可用，不会发起计算") from exc


def _previous(db, s, check):
    return s.one(
        db,
        ex.OFFERS,
        "generation=0 AND json_extract(specification,'$.action_key')=? "
        "ORDER BY sequence DESC LIMIT 1",
        check,
        required=False,
    )


def _same_offer(row, spec):
    # A fresh nonce, a longer window and a cosmetic edit never reopen consent.
    # Only the user can replace an obsolete, still undecided preview.
    if row["state"] == "withdrawn" and row["reason"] == REVIEW_CHANGED and "analysis" in spec:
        return False
    if row["state"] != "pending":
        return True
    old = json.loads(row["specification"])
    return all(
        old.get(k) == v
        for k, v in spec.items()
        if k not in {"request_key", "expires", "title", "step"}
    )


def prepare(s, qid, cmd=None, *, now=None):
    now = time.time() if now is None else now
    selection = cmd.selection if cmd else ""
    with s.transaction() as db:
        if cmd:
            replay = prior(
                db, s.scope, cmd.operation_id, "prepare_question", cmd.model_dump()
            )
            if replay:
                return replay
        spec, ctx, choices = inputs(db, s, qid, now, selection=selection)
        if cmd:
            require_version(spec["question_revision"], cmd.expected_revision)
            require_version(spec["follow_revision"], cmd.follow_revision)
        if choices:
            return {"options": choices}
        # Closing or deferring is durable. Time, model wording and a new
        # operation id do not manufacture a new scientific action.
        receipt_inputs = [{k: v for k, v in item.items() if k != "pinned"} for item in spec["inputs"]]
        check = digest([s.scope, qid, spec["prediction"], digest(receipt_inputs), spec["check"]])
        existing = _previous(db, s, check)
        if existing and not cmd:
            return {"offer_id": existing["offer_id"], "state": existing["state"]}
        previous = existing["offer_id"] if existing else None
    key = uid("offer")
    spec.update(
        action_key=check,
        request_key="qr-" + digest([s.scope, key])[7:39],
        title="按组核对正确数",
        step=("同意后先核对旧表字段，匹配才计数。结果只回到这道问题"
              if any(i.get("pending_header") for i in spec["inputs"])
              else "只读两份已冻结的预测表，结果只回到这道问题"),
        expires=now + WINDOW,
    )
    if "analysis" in spec:
        spec.update(title=spec["analysis"]["title"], step="只读这两份冻结预测，结果经独立校验后回到原题")
    spec["target"] = _describe(s, ctx, spec)
    binding = digest(spec)
    with s.transaction(write=True) as db:
        if cmd:
            replay = prior(
                db, s.scope, cmd.operation_id, "prepare_question", cmd.model_dump()
            )
            if replay:
                return replay
        revalidate(db, s, spec, now)
        existing = _previous(db, s, check)
        if existing and (
            not cmd or previous != existing["offer_id"] or _same_offer(existing, spec)
        ):
            result = {"offer_id": existing["offer_id"], "state": existing["state"]}
            if cmd:
                receipt(
                    db,
                    s.scope,
                    cmd.operation_id,
                    "prepare_question",
                    cmd.model_dump(),
                    result,
                    question_id=qid,
                )
            return result
        if (
            active(db, s)
            or ex.pending_op(db, s)
            or s.one(db, ex.OFFERS, "state='approved'", required=False)
        ):
            raise Conflict("请等当前检查结束")
        close(db, s, qid=qid)
        authority.register(s)
        notice = ex._notify(db, s, spec, key, "pending")
        stamp = utc_now_iso()
        insert(
            db,
            ex.OFFERS,
            s.scope,
            offer_id=key,
            revision=1,
            generation=0,
            plan_revision=0,
            decision_id=spec["decision_id"],
            binding=binding,
            specification=canonical_json(spec),
            state="pending",
            reason="",
            notice_id=notice,
            created_at=stamp,
            updated_at=stamp,
        )
        result = {"offer_id": key, "state": "pending"}
        if cmd:
            receipt(
                db,
                s.scope,
                cmd.operation_id,
                "prepare_question",
                cmd.model_dump(),
                result,
                question_id=qid,
            )
        return result


def suggest(s, qid, now):
    try:
        return prepare(s, qid, now=now)
    except followups.UNAVAILABLE:
        # An absent gateway, missing files or disabled grant stays a suggestion.
        return None


def respond(s, cmd, *, now=None):
    now = time.time() if now is None else now
    if not followups.enabled(23) or not followups.enabled(21):
        from .paper_queries import retire_disabled

        retire_disabled(s)
    request = cmd.model_dump(exclude_none=True)
    with s.transaction() as db:
        old = prior(db, s.scope, cmd.operation_id, "question_choice", request)
        if old:
            return old
        row = ex._check_offer(db, s, cmd)
        spec = json.loads(row["specification"])
        require_version(row["revision"], cmd.expected_revision)
        if cmd.action == "approve":
            if not cmd.confirm_once or row["state"] != "pending":
                raise Conflict("请明确同意仅执行这一次")
            if "analysis" in spec and cmd.analysis_digest != analysis_methods.binding(spec):
                raise Conflict("请在能显示完整方法与限制的原核对卡上确认本次分析")
            if "analysis" not in spec and cmd.analysis_digest:
                raise Conflict("本次申请不含附加分析")
            session = revalidate(db, s, spec, now)
    if cmd.action == "approve" and _describe(s, session, spec) != spec["target"]:
        raise Conflict("目标版本、输入契约或价格发生变化")
    with s.transaction(write=True) as db:
        old = prior(db, s.scope, cmd.operation_id, "question_choice", request)
        if old:
            return old
        row = ex._check_offer(db, s, cmd)
        require_version(row["revision"], cmd.expected_revision)
        action, state = cmd.action, row["state"]
        if action == "approve":
            if (
                active(db, s)
                or ex.pending_op(db, s)
                or s.one(db, ex.OFFERS, "state='approved'", required=False)
            ):
                raise Conflict("本课题已有一项计算未结清")
            if not s.one(
                db,
                "research_notices",
                "action_id=? AND notice_id=? AND pending=1",
                cmd.offer_id,
                row["notice_id"],
                required=False,
            ):
                raise Conflict("原待办不可用")
            revalidate(db, s, spec, now)
            authority.register(s)
            insert(
                db,
                JOBS,
                s.scope,
                offer_id=cmd.offer_id,
                question_id=spec["question_id"],
                decision_id=spec["decision_id"],
                binding=cmd.binding,
                request_key=spec["request_key"],
                channel=counter.CHANNEL,
                state="approved",
                created=now,
                updated=now,
                receipt=canonical_json(
                    {"approval": cmd.operation_id, "approved_at": now}
                ),
            )
            target = "approved"
        elif action in ("defer", "reject") and state == "pending":
            target = "deferred" if action == "defer" else "rejected"
        elif action == "reopen" and state == "deferred":
            revalidate(db, s, spec, now)
            target = "pending"
        elif action == "withdraw" and state in (
            "pending",
            "deferred",
            "approved",
            "dispatched",
            "uncertain",
        ):
            target = "withdrawn"
        elif action == "reconcile" and active(db, s):
            authority.register(s)
            from . import wake

            wake.stage(db, "dispatch", s.scope)
            target = state
        else:
            raise Conflict("本次操作已结束或状态已变化")
        if target != state:
            ex.transition(db, s, row, target)
            if spec.get("review") and target in ("rejected", "withdrawn"):
                from .inquiry import current, update
                follow = followups.get(db, s, spec["question_id"])
                if follow and follow["revision"] == spec["follow_revision"]:
                    run = current(db, s, follow)
                    if run and run["phase"] == "decision":
                        update(db, s, run, now, phase="waiting",
                               reason="rejected" if target == "rejected" else "withdrawn_offer",
                               projection=json.loads(run["projection"]))
        result = {
            "offer_id": cmd.offer_id,
            "state": target,
            "revision": row["revision"] + int(target != state),
        }
        receipt(
            db,
            s.scope,
            cmd.operation_id,
            "question_choice",
            request,
            result,
            question_id=spec["question_id"],
        )
        return result


def public(db, s, row, spec):
    link = s.one(db, JOBS, "offer_id=?", row["offer_id"], required=False)
    data = {
        k: row[k]
        for k in (
            "offer_id",
            "revision",
            "binding",
            "state",
            "reason",
            "notice_id",
            "decision_id",
            "created_at",
            "updated_at",
        )
    }
    data.update(
        kind=KIND,
        question_id=spec["question_id"],
        title=spec["title"],
        step=spec["step"],
        target_version=spec["target"]["version"],
        contract=spec["target"]["output"],
        limits=spec["target"]["limits"],
        expires=spec["expires"],
        inputs=[
            {
                "label": f"第{i}批",
                "size": v["size"],
                "version": v["sha256"][:8],
                "rows": v.get("rows"),
            }
            for i, v in enumerate(spec["inputs"], 1)
        ],
    )
    if link:
        info = json.loads(link["receipt"])
        data.update(
            job_state=link["state"],
            accepted_id=link["accepted_id"],
            job_id=link["job_id"],
            charge=info.get("charge"),
            result_state=info.get("outcome"),
        )
        data["workspace"] = {
            "execution_channel": "research",
            "execution_location": "local",
            "issue_identifier": link["accepted_id"],
            "job_id": link["job_id"],
            "status": link["state"],
            "research_receipt": {
                k: info[k]
                for k in (
                    "approved_at",
                    "accepted_at",
                    "started_at",
                    "returned_at",
                    "settled_at",
                    "outcome",
                )
                if k in info
            },
        }
    if row["state"] == "withdrawn" and row["reason"] == REVIEW_CHANGED:
        data.update(unavailable=True, inputs=[])
    elif row["state"] in ("pending", "deferred"):
        try:
            revalidate(db, s, spec, time.time(), passive=True)
        except followups.UNAVAILABLE as exc:
            data.update(
                unavailable=True,
                inputs=[],
                reason=str(exc)
                if isinstance(exc, (Conflict, PermissionError))
                else "本次授权或材料已不可用",
            )
    else:
        f = followups.get(db, s, spec["question_id"])
        if not f or f["state"] != "active" or f["generation"] != spec["access"]:
            data["inputs"] = []
        else:
            try:
                followups.authority(s, f, now=time.time())
                question_inputs.verify_files(db, s, spec)
            except followups.UNAVAILABLE:
                data["inputs"] = []
    if "analysis" in spec and data.get("inputs") and not data.get("unavailable"):
        data.update(analysis=spec["analysis"], analysis_digest=analysis_methods.binding(spec))
    return data


def for_question(db, s, qid):
    if schema_version(db) < 32:
        return {}
    row = s.one(
        db,
        ex.OFFERS,
        "generation=0 AND json_extract(specification,'$.question_id')=? "
        "ORDER BY sequence DESC LIMIT 1",
        qid,
        required=False,
    )
    display = {}
    if row:
        display["question_offer"] = public(db, s, row, json.loads(row["specification"]))
        if not (
            row["state"] == "pending" and display["question_offer"].get("unavailable")
            or row["state"] == "withdrawn" and row["reason"] == REVIEW_CHANGED
        ):
            return display
    f = followups.get(db, s, qid)
    if (
        not f
        or f["state"] != "active"
        or not f["finding_id"]
        or json.loads(f["rule"])["kind"] != "composition"
        or (json.loads(f["result"]).get("reason") != "missing"
            and not (json.loads(f["rule"]).get("inquiry") and analysis_methods.enabled(db)))
    ):
        return display
    try:
        _, _, options = inputs(db, s, qid, time.time(), passive=True)
    except followups.UNAVAILABLE:
        return {**display, **analysis_methods.preview(db, s, f, time.time())}
    return (
        dict(display, file_options=options)
        if options
        else dict(display, can_propose=True)
    )
