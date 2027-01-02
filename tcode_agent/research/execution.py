"""Per-action consent. A notification, a judgment and permission to run are distinct records."""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime

from . import wake
from .continuation_store import ResearchContinuationStore, _LIMITS, update_policy
from .decision_models import DecisionPreview
from .decision_schema import SCOPE_WHERE
from .decision_store import Conflict, digest, insert, prior, receipt, require_version, uid
from .execution_contract import (
    COST,
    ExecutionChoice,
    ExecutionPreference,
    PrepareExecution,
    PrepareQuestion,
    QuestionChoice,
    operation,
    template,
)
from .models import canonical_json, utc_now_iso
from .notifications import publish, record_change
from .schema import schema_version

OFFERS = "research_execution_offers"
PREFERENCES = "research_execution_preferences"
OPS = "research_continuation_ops"
OPEN = ("pending", "deferred", "waiting_goal", "approved")
IN_FLIGHT = ("reserved", "prepared", "linked", "ready", "dispatched", "uncertain")
logger = logging.getLogger(__name__)


def preference(db, s):
    row = s.one(db, PREFERENCES, "1", required=False)
    if not row:
        return dict(mode="ask", revision=0, scope={}, used=0)
    return dict(
        mode=row["mode"], revision=row["revision"], scope=json.loads(row["scope_json"]), used=row["used"]
    )


def pending_op(db, s):
    return s.one(db, OPS, "kind='dispatch' AND state NOT IN ('void','settled')", required=False)


def deadline(row):
    start = row["started_at"]
    return (
        datetime.fromisoformat(start.replace("Z", "+00:00")).timestamp() + row["max_minutes"] * 60
        if start and row["max_minutes"]
        else 0
    )


def limit(row, *, allocated=False):
    if deadline(row) and time.time() >= deadline(row):
        return "time_limit_reached"
    for field, used, code in (
        ("max_runs", "runs_started", "run"),
        ("max_tokens", "tokens_used", "token"),
        ("max_cost_micros", "cost_used_micros", "cost"),
        ("max_tool_calls", "tool_calls_used", "tool_call"),
        ("max_failures", "failures_used", "failure"),
    ):
        if row[field] and row[used] - int(allocated and field == "max_runs") >= row[field]:
            return code + "_limit_reached"
    return ""


def allowed(row, *, allocated=False):
    if not row or not row.get("plan_revision") or row["status"] == "stopped" or row["phase"] == "user_paused":
        raise Conflict("研究已暂停或结束，请核对课题状态")
    if not row["max_runs"] or not row["max_minutes"] or limit(row, allocated=allocated):
        raise Conflict("请先核对研究轮次和截止时间")


def _route(db, s, row):
    if not row or not row["current_decision_id"]:
        raise Conflict("请先按已确认的计划检查材料")
    decision = s.decision(db, row["current_decision_id"])
    if any(row[k] != decision[k] for k in ("continuation_id", "generation", "plan_revision")):
        raise Conflict("原计划已更新，请重新检查")
    body = json.loads(decision["body"])
    if body.get("quality") == "stale":
        raise Conflict("依据已失效，请先检查材料")
    return decision, body


def resolve(s, *, allocated=False):
    """Re-evaluate the original selection, including the empty/automatic selection."""
    from ..server import research_authority as authority
    from .decision_service import DecisionService, _collect

    authority_id = authority.binding(s)
    with s.transaction() as db:
        row = s.policy(db, required=False)
        allowed(row, allocated=allocated)
        decision, body = _route(db, s, row)
        pref = preference(db, s)
        if pref["mode"] == "suggest":
            raise Conflict("此课题目前仅提供建议")
        cmd = DecisionPreview(
            plan_revision=row["plan_revision"],
            input_ids=body.get("_snapshot", {}).get("selection", body["input_ids"]),
        )
        _, plan, exp, _, selected, _, stamp = _collect(db, s, cmd)
        if (
            row["current_experiment_id"] != exp["experiment_id"]
            or row["source_run_id"] != exp["workflow_run_id"]
        ):
            raise Conflict("实验来源已改变，请核对计划")
        if not exp["frozen_at"] or exp["status"] != "completed":
            raise Conflict("请先在实验中完成并冻结原记录，保留原始版本")
        present = s.one(
            db,
            "research_experiments",
            "source_experiment_id=? AND created_by<>'research_dispatch' "
            "AND frozen_at='' AND status IN ('planned','running')",
            exp["experiment_id"],
            required=False,
        )
        if present:
            raise Conflict("该来源已有在途实验，请先核对原号")
    app = DecisionService(**s.owner, research_id=s.research_id)
    current, latest, _, _ = app._evaluate(cmd, goal=body.get("goal"))
    if (
        latest != stamp
        or current["input_digest"] != decision["input_digest"]
        or current["action"] != body["action"]
        or current["execution"] not in {"succeeded", "not_started"}
    ):
        raise Conflict("计划、材料、运行或假说发生变化，请重新检查")
    action = operation(plan, body, selected)
    goals = authority.goals(s, exp["experiment_id"], body, selected)
    limits = {key: row[key] for key in _LIMITS}
    template_id = digest(template().to_dict(include_prompt_content=True))
    sources = [
        {k: m[k] for k in ("input_id", "role", "source", "source_version", "source_type", "digest", "origin")}
        for m in selected
    ]
    # A subsequent independent batch may have its own ID but must use the exact
    # same registered source, plan, primary data, cost ceiling and method.
    scope = digest(
        [
            authority_id,
            row["generation"],
            row["plan_revision"],
            plan["digest"],
            limits,
            template_id,
            COST,
            action["method"],
            action["target"],
            goals,
            sorted(
                (
                    m["role"],
                    m["source_type"],
                    m["source"],
                    (m["source_version"], m["digest"]) if m["role"] in ("observation", "baseline") else (),
                )
                for m in sources
            ),
        ]
    )
    # Re-registering identical values under new row IDs never buys another automatic trial.
    round_key = digest([plan["experiment_id"], action["method"], action["target"], action["payload"]])
    return dict(
        **action,
        purpose=plan["purpose"],
        decision_id=decision["decision_id"],
        basis=body["summary"],
        selection=cmd.input_ids,
        inputs=sources,
        input_digest=current["input_digest"],
        generation=row["generation"],
        plan_revision=row["plan_revision"],
        plan_digest=plan["digest"],
        source_experiment_id=exp["experiment_id"],
        source_run_id=exp["workflow_run_id"],
        source_frozen_at=exp["frozen_at"],
        authority=authority_id,
        template=template_id,
        limits=limits,
        cost=COST,
        goals=goals,
        stamp=stamp,
        round_key=round_key,
        scope=scope,
        permission_revision=pref["revision"],
        stop=plan["stop_condition"],
    )


def verify(db, s, spec, *, allocated=False):
    """Repeat cheap checks inside the short transaction that consumes authority."""
    from .decision_service import _collect

    row = s.policy(db)
    allowed(row, allocated=allocated)
    if (
        row["current_decision_id"] != spec["decision_id"]
        or row["generation"] != spec["generation"]
        or row["plan_revision"] != spec["plan_revision"]
        or any(row[k] != v for k, v in spec["limits"].items())
    ):
        raise Conflict("执行范围已变化，请重新核对")
    cmd = DecisionPreview(plan_revision=spec["plan_revision"], input_ids=spec["selection"])
    if _collect(db, s, cmd)[-1] != spec["stamp"]:
        raise Conflict("材料或假说已变化，请重新检查")
    pref = preference(db, s)
    require_version(pref["revision"], spec["permission_revision"])
    if pref["mode"] == "suggest":
        raise Conflict("已关闭执行")
    return row, pref


def can_auto(pref, spec, *, counted=False):
    scope = pref["scope"]
    return bool(
        pref["mode"] == "limited"
        and scope.get("key") == spec["scope"]
        and scope.get("until", 0) > time.time()
        and pref["used"] - int(counted) < scope.get("count", 0)
    )


def transition(db, s, offer, state, reason="", *, dispatch_id=None):
    dispatch_id = offer["dispatch_id"] if dispatch_id is None else dispatch_id
    cursor = db.execute(
        f"UPDATE {OFFERS} SET revision=revision+1,state=?,reason=?,dispatch_id=?,updated_at=? "
        f"WHERE {SCOPE_WHERE} AND offer_id=? AND revision=?",
        (state, reason, dispatch_id, utc_now_iso(), *s.scope, offer["offer_id"], offer["revision"]),
    )
    if not cursor.rowcount:
        raise Conflict("此项刚刚已由另一窗口处理，请刷新")
    wake.stage(db, "dispatch", s.scope, f"{offer['offer_id']}:{offer['revision']+1}")
    db.execute(
        f"UPDATE research_notices SET pending=? WHERE {SCOPE_WHERE} AND action_id=?",
        (int(state in ("pending", "waiting_goal", "uncertain")), *s.scope, offer["offer_id"]),
    )


def revoke(db, s, reason, *, reset=False):
    if schema_version(db) < 29:
        return
    for row in db.execute(
        f"SELECT * FROM {OFFERS} WHERE {SCOPE_WHERE} "
        "AND state IN ('pending','deferred','waiting_goal','approved')",
        s.scope,
    ).fetchall():
        transition(db, s, dict(row), "withdrawn", reason)
    if reset:
        pref = preference(db, s)
        mode = "suggest" if pref["mode"] == "suggest" else "ask"
        db.execute(
            "INSERT OR REPLACE INTO research_execution_preferences VALUES(?,?,?,?,?,?,?,?,?)",
            (*s.scope, pref["revision"] + 1, mode, "{}", 0, utc_now_iso()),
        )


def _stop_unclaimed(db, s):
    policy = s.policy(db, required=False)
    if policy and policy["phase"] == "dispatching" and policy["status"] == "running" and not pending_op(db, s):
        update_policy(db, policy, status="paused", phase="review_required", stop_reason="consent_withdrawn")


def retire_disabled(s):
    """A scheduler observation of a disabled service cancels unspent authority permanently."""
    from .config import load_research_settings
    from ..server.research_authority import account_for

    def closed():
        settings = load_research_settings()
        return (
            not settings.controlled_available
            or settings.mode_for(*s.scope[:2], account_for(s).root) != "suggest"
        )

    def pending(db):
        return schema_version(db) >= 29 and (
            preference(db, s)["mode"] == "limited"
            or s.one(
                db,
                OFFERS,
                "state IN ('pending','deferred','waiting_goal','approved')",
                required=False,
                columns="offer_id",
            )
        )

    if not closed():
        return
    with s.transaction() as db:
        if not pending(db):
            return
    with s.transaction(write=True) as db:
        if pending(db) and closed():
            revoke(db, s, "服务或用户已关闭执行", reset=True)
            _stop_unclaimed(db, s)


def wakeup_state(db, s):
    """Return whether recovery or revocation monitoring is still necessary."""
    if schema_version(db) < 29:
        return "idle"
    from .question_execution import active
    if active(db,s):
        return "recover"
    if pending_op(db, s) or s.one(db, OFFERS, "state='approved'", columns="offer_id", required=False):
        return "recover"
    if s.one(db, OFFERS, "state IN ('pending','deferred','waiting_goal')", columns="offer_id", required=False):
        return "waiting"
    pref = preference(db, s)
    if (
        pref["mode"] == "limited"
        and pref["scope"].get("until", 0) > time.time()
        and pref["used"] < pref["scope"].get("count", 0)
    ):
        return "waiting"
    return "idle"


def _check_offer(db, s, cmd):
    row = s.one(db, OFFERS, "offer_id=?", cmd.offer_id)
    if bool(json.loads(row["specification"]).get("kind") == "question_check") != isinstance(cmd, QuestionChoice):
        raise Conflict("请使用与当前检查类型匹配的单次确认")
    if row["binding"] != cmd.binding or row["binding"] != digest(json.loads(row["specification"])):
        raise Conflict("请核对原申请与执行范围")
    return row


def _notify(db, s, spec, key, state):
    action = "等待目标交接" if state == "waiting_goal" else "待你确认"
    notice = publish(
        db,
        s,
        dict(
            kind="approval",
            event_id=key,
            committed=True,
            verified=True,
            action_id=key,
            pending=True,
            blocking=True,
            important=True,
            original_channel="research_execution",
            question_id=spec.get("question_id",""),
            decision_id=spec["decision_id"],
            title=spec["title"] + " · " + action,
            summary=spec["step"] + "。仅在本机运行一次，不调用模型或外部服务。",
            reason="execution_approval",
            facts=[key, spec["input_digest"]],
            refs=[i["input_id"] for i in spec["inputs"]],
        ),
    )
    if not notice:
        raise Conflict("待办未保存，本次不会执行，请稍后重新核对")
    return notice


def _consent(db, s, row, *, automatic=False):
    from .question_execution import active
    if active(db,s):
        raise Conflict("本课题已有一项核对未结清")
    spec = json.loads(row["specification"])
    current, pref = verify(db, s, spec)
    if pending_op(db, s):
        raise Conflict("请先核对上次执行回执")
    if not s.one(
        db,
        "research_notices",
        "action_id=? AND notice_id=? AND pending=1",
        row["offer_id"],
        row["notice_id"],
        required=False,
    ):
        raise Conflict("原审批已失效，请刷新")
    if automatic and not can_auto(pref, spec):
        raise Conflict("限定授权已失效")
    mode = "limited" if automatic else "once"
    transition(db, s, row, "approved", mode)
    receipt(
        db,
        s.scope,
        "@consent:" + row["offer_id"],
        "consent",
        row["binding"],
        dict(mode=mode, actor=s.user_id, notice_id=row["notice_id"], revision=pref["revision"]),
        generation=current["generation"],
        binding_digest=row["binding"],
        decision_id=row["decision_id"],
    )
    update_policy(
        db,
        current,
        phase="dispatching",
        status="running",
        stop_reason="",
        started_at=current["started_at"] or utc_now_iso(),
    )


def _completed_or_busy(db, s, spec):
    return pending_op(db, s) or s.one(
        db,
        OPS,
        "kind='dispatch' AND state<>'void' AND generation=? AND round_key=?",
        spec["generation"],
        spec["round_key"],
        required=False,
        columns="operation_id",
    )


def _can_present_again(db, s, row):
    return (
        row["state"] == "withdrawn"
        and not row["dispatch_id"]
        and not s.one(
            db,
            OPS,
            "operation_id=?",
            "@consent:" + row["offer_id"],
            required=False,
        )
    )


def prepare(s, cmd: PrepareExecution | PrepareQuestion | None = None, *, auto=False, decision_id=""):
    from ..server import research_authority

    if isinstance(cmd, PrepareQuestion):
        from . import question_execution
        return question_execution.prepare(s, cmd.question_id, cmd)

    if cmd:
        with s.transaction() as db:
            replay = prior(db, s.scope, cmd.operation_id, "prepare_execution", cmd.model_dump())
            if replay:
                return replay
    spec = resolve(s)
    if (cmd and cmd.decision_id != spec["decision_id"]) or (decision_id and decision_id != spec["decision_id"]):
        raise Conflict("当前判断已变化，请刷新")
    binding = digest(spec)
    with s.transaction(write=True) as db:
        current, pref = verify(db, s, spec)
        if cmd:
            replay = prior(db, s.scope, cmd.operation_id, "prepare_execution", cmd.model_dump())
            if replay:
                return replay
            require_version(current["revision"], cmd.expected_revision)
            require_version(current["generation"], cmd.generation)
        if _completed_or_busy(db, s, spec):
            raise Conflict("请核对原运行和回执，这批材料不会重复执行")
        # Serialize registration with retirement. A crash before COMMIT can
        # leave a superfluous locator, never an approved operation without one.
        research_authority.register(s)
        waiting = any(item["handoff"] or item["waiting"] for item in spec["goals"])
        row = s.one(db, OFFERS, "binding=?", binding, required=False)
        if row:
            if cmd and _can_present_again(db, s, row):
                # A withdrawal does not complete the original goal's hand-off.
                prior_handoff = s.one(
                    db,
                    OPS,
                    "kind='goal_handoff' AND operation_id=? AND binding_digest=?",
                    "@handoff:" + row["offer_id"],
                    binding,
                    required=False,
                )
                transition(db, s, row, "waiting_goal" if waiting and not prior_handoff else "pending")
            result = dict(offer_id=row["offer_id"])
            authorized = False
        else:
            revoke(db, s, "判断或范围已变更")
            key, now = uid("offer"), utc_now_iso()
            state = "waiting_goal" if waiting else "pending"
            notice = _notify(db, s, spec, key, state)
            insert(
                db,
                OFFERS,
                s.scope,
                offer_id=key,
                binding=binding,
                generation=spec["generation"],
                plan_revision=spec["plan_revision"],
                decision_id=spec["decision_id"],
                revision=1,
                state=state,
                reason="",
                specification=canonical_json(spec),
                notice_id=notice,
                created_at=now,
                updated_at=now,
            )
            authorized = (
                auto
                and not waiting
                and can_auto(pref, spec)
                and not s.one(
                    db,
                    OFFERS,
                    "generation=? AND offer_id<>? AND json_extract(specification, '$.round_key')=?",
                    spec["generation"],
                    key,
                    spec["round_key"],
                    required=False,
                    columns="offer_id",
                )
            )
            if authorized:
                _consent(db, s, s.one(db, OFFERS, "offer_id=?", key), automatic=True)
            result = dict(offer_id=key)
        if cmd:
            receipt(db, s.scope, cmd.operation_id, "prepare_execution", cmd.model_dump(), result)
    if authorized:
        ResearchContinuationStore.advance(s.research_id, **s.owner)
    return result


def after_decision(s, saved):
    """Outbox projection cannot undo a committed judgment. GET never calls this hook."""
    if not saved["continuation_id"]:
        return
    body = json.loads(saved["body"])
    if body["action"] not in {"BRANCH", "CONCLUDE"} or body.get("blockers") or body["quality"] != "usable":
        return
    try:
        prepare(s, auto=saved["kind"] == "evaluate", decision_id=saved["decision_id"])
    except (LookupError, ValueError, PermissionError):
        return
    except Exception:
        logger.warning("无法生成执行待办，请通过原判断重新核对", exc_info=False)


def respond(s, cmd: ExecutionChoice | QuestionChoice):
    if isinstance(cmd, QuestionChoice):
        from . import question_execution
        return question_execution.respond(s, cmd)
    request = cmd.model_dump()
    with s.transaction() as db:
        old = prior(db, s.scope, cmd.operation_id, "execution_choice", request)
        if old:
            return old
    spec = resolve(s) if cmd.action in {"approve", "handoff", "reopen"} else None
    with s.transaction(write=True, allow_archived=cmd.action in {"reject", "withdraw", "reconcile"}) as db:
        old = prior(db, s.scope, cmd.operation_id, "execution_choice", request)
        if old:
            return old
        row = _check_offer(db, s, cmd)
        require_version(row["revision"], cmd.expected_revision)
        if spec:
            if digest(spec) != row["binding"]:
                raise Conflict("依据、目标、模板或权限已变化，请重查后再确认")
            verify(db, s, spec)
        state, choice = row["state"], cmd.action
        if choice == "approve" and state == "pending":
            _consent(db, s, row)
        elif choice == "handoff" and state == "waiting_goal":
            if any(g["waiting"] for g in spec["goals"]):
                raise Conflict("请先完成目标中的待办，再由本人交还控制权")
            receipt(
                db,
                s.scope,
                "@handoff:" + row["offer_id"],
                "goal_handoff",
                spec["goals"],
                dict(
                    actor=s.user_id,
                    source=spec["source_experiment_id"],
                    run=spec["source_run_id"],
                    goals=spec["goals"],
                ),
                binding_digest=row["binding"],
                decision_id=row["decision_id"],
            )
            transition(db, s, row, "pending")
        elif choice == "defer" and state == "pending":
            transition(db, s, row, "deferred")
        elif choice == "reopen" and state == "deferred":
            transition(db, s, row, "pending")
        elif choice == "reject" and state in ("pending", "deferred", "waiting_goal"):
            transition(db, s, row, "rejected", "本次已拒绝")
        elif choice == "withdraw" and state in (*OPEN, "reserved", "prepared", "linked", "ready"):
            transition(db, s, row, "withdrawn", "已撤销本次许可")
            policy = s.policy(db)
            if policy["status"] == "running":
                update_policy(
                    db, policy, status="paused", phase="review_required", stop_reason="consent_withdrawn"
                )
        elif choice == "reconcile" and state in IN_FLIGHT:
            op = pending_op(db, s)
            if not op or op["operation_id"] != row["dispatch_id"]:
                raise Conflict("请核对原运行编号")
        else:
            raise Conflict("此项已处理或已过期，请查看最新记录")
        result = dict(offer_id=row["offer_id"], action=choice)
        receipt(
            db,
            s.scope,
            cmd.operation_id,
            "execution_choice",
            request,
            result,
            decision_id=row["decision_id"],
            binding_digest=row["binding"],
            generation=row["generation"],
        )
        record_change(
            db,
            s,
            subject_id=row["offer_id"],
            subject_type="execution",
            event_id=cmd.operation_id,
            kind="execution_" + choice,
        )
    if choice in ("approve", "reconcile", "withdraw"):
        ResearchContinuationStore.advance(s.research_id, **s.owner)
    return result


def configure(s, cmd: ExecutionPreference):
    request = cmd.model_dump()
    with s.transaction() as db:
        old = prior(db, s.scope, cmd.operation_id, "execution_mode", request)
        if old:
            return old
    limited = cmd.mode == "limited"
    spec = resolve(s) if limited else None
    with s.transaction(write=True) as db:
        old = prior(db, s.scope, cmd.operation_id, "execution_mode", request)
        if old:
            return old
        pref = preference(db, s)
        require_version(pref["revision"], cmd.expected_revision)
        scope = {}
        if limited:
            row = _check_offer(db, s, cmd)
            require_version(row["revision"], cmd.offer_revision)
            if (
                not cmd.confirm_scope
                or row["state"] != "pending"
                or digest(spec) != cmd.binding
                or any(g["waiting"] or g["handoff"] for g in spec["goals"])
            ):
                raise Conflict("请核对当前待办，并明确同意范围、用量和期限")
            current, _ = verify(db, s, spec)
            if _completed_or_busy(db, s, spec) or cmd.count > current["max_runs"] - current["runs_started"]:
                raise Conflict("请在剩余轮次内设置授权次数")
            until = time.time() + int(cmd.hours) * 3600
            scope = dict(
                key=spec["scope"],
                count=cmd.count,
                until=min(deadline(current) or until, until),
                plan_revision=spec["plan_revision"],
                template=spec["template"],
                authority=spec["authority"],
                title=spec["title"],
                source=spec["source_experiment_id"],
            )
        else:
            revoke(db, s, "执行权限已调整")
            _stop_unclaimed(db, s)
        revision = pref["revision"] + 1
        db.execute(
            "INSERT OR REPLACE INTO research_execution_preferences VALUES(?,?,?,?,?,?,?,?,?)",
            (*s.scope, revision, cmd.mode, canonical_json(scope), 0, utc_now_iso()),
        )
        if limited:
            # Keep the same notice and consent in one transaction. An expired
            # window cannot approve after a defer/reopen or a preference change.
            spec["permission_revision"] = revision
            changed = db.execute(
                f"UPDATE {OFFERS} SET specification=?,binding=? WHERE {SCOPE_WHERE} "
                "AND offer_id=? AND binding=? AND revision=? AND state='pending'",
                (canonical_json(spec), digest(spec), *s.scope, cmd.offer_id, cmd.binding, cmd.offer_revision),
            )
            if not changed.rowcount:
                raise Conflict("待办已变化，请重新核对")
            _consent(db, s, s.one(db, OFFERS, "offer_id=?", cmd.offer_id), automatic=True)
        result = dict(mode=cmd.mode, revision=revision)
        receipt(db, s.scope, cmd.operation_id, "execution_mode", request, result, binding_digest=digest(scope))
    ResearchContinuationStore.advance(s.research_id, **s.owner)
    return result


def _public(db, s, row):
    spec = json.loads(row["specification"])
    if spec.get("kind") == "question_check":
        from .question_execution import public
        return public(db, s, row, spec)
    out = {
        k: row[k]
        for k in (
            "offer_id",
            "binding",
            "state",
            "reason",
            "revision",
            "notice_id",
            "decision_id",
            "generation",
            "plan_revision",
            "created_at",
            "updated_at",
            "dispatch_id",
        )
    }
    out.update(
        {
            k: spec[k]
            for k in (
                "title",
                "purpose",
                "step",
                "basis",
                "cost",
                "limits",
                "source_experiment_id",
                "source_run_id",
                "method",
                "stop",
            )
        }
    )
    out["inputs"] = [
        {k: item[k] for k in ("input_id", "source", "role", "source_version")} for item in spec["inputs"]
    ]
    out["waiting"] = next((g["waiting"] for g in spec["goals"] if g["waiting"]), "")
    out["missing"] = [key for g in spec["goals"] for key in g["receipt"]["missing"]]
    out["allow_scope"] = not any(g["handoff"] or g["waiting"] for g in spec["goals"])
    if row["dispatch_id"]:
        op = s.one(db, OPS, "operation_id=?", row["dispatch_id"])
        out.update(
            run_id=op["reserved_run_id"],
            experiment_id=op["reserved_experiment_id"],
            result=json.loads(op["response_ref"]).get("result"),
            accepted=bool(json.loads(op["response_ref"]).get("accepted_at")),
        )
    return out


def view(s, *, decision_id=""):
    from ..server import research_authority

    reason = ""
    authority = ""
    try:
        authority = research_authority.binding(s)
    except PermissionError as exc:
        reason = str(exc)
    with s.transaction() as db:
        if schema_version(db) < 29:
            return dict(
                enabled=False,
                reason="请先升级研究库",
                preference=dict(mode="ask", revision=0, scope={}, used=0),
                offers=[],
                can_prepare=False,
            )
        pref, current = preference(db, s), s.policy(db, required=False) or {}
        items = db.execute(
            f"SELECT * FROM {OFFERS} WHERE {SCOPE_WHERE} AND generation>0 AND (?='' OR decision_id=?) "
            "ORDER BY sequence DESC LIMIT 15",
            (*s.scope, decision_id, decision_id),
        ).fetchall()
        offers = [_public(db, s, dict(r)) for r in items]
        checks = [_public(db,s,dict(r)) for r in db.execute(
            f"SELECT * FROM {OFFERS} WHERE {SCOPE_WHERE} AND generation=0 "
            "AND json_extract(specification,'$.kind')='question_check' "
            "AND (?='' OR decision_id=?) ORDER BY sequence DESC LIMIT 15",
            (*s.scope, decision_id, decision_id))] if schema_version(db) >= 32 else []
    selected = current.get("current_decision_id")
    can_prepare = False
    eligible_scope = False
    if not reason and selected and (not decision_id or selected == decision_id):
        try:
            spec = resolve(s, allocated=any(i["state"] in ("linked", "ready", "dispatched") for i in offers))
            eligible_scope = can_auto(pref, spec)
            with s.transaction() as db:
                can_prepare = not _completed_or_busy(db, s, spec) and (
                    not offers or offers[0]["binding"] != digest(spec) or _can_present_again(db, s, offers[0])
                )
            if offers and offers[0]["state"] in OPEN and offers[0]["binding"] != digest(spec):
                reason = "原申请的依据已经改变，请重新核对"
        except (Conflict, PermissionError, LookupError, ValueError) as exc:
            reason = str(exc) if not isinstance(exc, LookupError) else "请重新核对来源记录"
    scope = pref["scope"]
    if pref["mode"] == "limited":
        pref["active"] = bool(eligible_scope and authority and scope.get("authority") == authority)
    pref["scope"] = {
        k: v for k, v in scope.items() if k in ("count", "until", "title", "plan_revision", "source")
    }
    return dict(
        enabled=bool(authority),
        reason=reason,
        preference=pref,
        offers=offers,
        question_offers=checks,
        can_prepare=can_prepare,
        current_decision_id=selected or "",
        generation=current.get("generation", 0),
        revision=current.get("revision", 0),
        deadline=deadline(current) if current else 0,
        remaining=max(0, current.get("max_runs", 0) - current.get("runs_started", 0)),
    )
