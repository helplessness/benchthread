"""Long-lived questions are independent of experiments, workflow grants and Goal lifetimes."""
from __future__ import annotations

import json

from .decision import QUESTION_RULES, evaluate_recheck
from .decision_materials import materials
from .decision_models import QuestionAction, QuestionDraft, Recheck, TrackQuestion
from .decision_schema import SCOPE_WHERE
from .decision_store import Conflict, digest, insert, prior, receipt, require_version, uid
from .models import canonical_json, utc_now_iso
from .notifications import publish_decision, rebuild, record_change, timestamp


def question_view(row):
    return {**{k: row[k] for k in ("question_id", "revision", "content_revision", "tracking_state",
                                   "snoozed_until", "text", "purpose", "missing_info", "created_at", "sequence")},
            "origin_refs": json.loads(row["origin_refs"]), "revisit_when": json.loads(row["revisit_when"])}


def decision_view(row, *, compact=False):
    body = json.loads(row["body"])
    body.pop("_snapshot", None)
    if compact:
        body = {k: v for k, v in body.items() if k in (
            "summary", "action", "action_label", "phase", "review", "quality", "execution", "reason_codes",
            "required_information", "experiment_id", "target", "outcome", "blockers", "execution_ref")}
    return {**body, **{k: row[k] for k in ("decision_id", "question_id", "question_revision", "plan_revision",
            "input_digest", "generation", "revision", "kind", "supersedes_id", "created_at", "sequence", "actor")}}


def _write(db, store, draft, *, state, until="", old=None):
    qid = old["question_id"] if old else uid("question")
    content = dict(text=draft.text, purpose=draft.purpose, origin_refs=canonical_json(sorted(set(draft.origin_refs))),
                   missing_info=draft.missing_info, revisit_when=canonical_json(draft.revisit_when.model_dump()))
    changed = not old or any(old[k] != v for k, v in content.items())
    for ref in draft.origin_refs:
        if not any(store.one(db, table, f"{column}=?", ref, required=False, columns=column)
                   for table, column in (("research_decision_inputs", "input_id"), ("research_findings", "finding_id"),
                                         ("research_experiments", "experiment_id"), ("research_hypotheses", "hypothesis_id"))):
            raise LookupError("问题的原始依据不存在")
    revision = old["revision"] + 1 if old else 1
    insert(db, "research_questions", store.scope, **content, question_id=qid, revision=revision,
           content_revision=(old["content_revision"] if old else 0) + int(changed),
           tracking_state=state, snoozed_until=until, actor=store.user_id, created_at=utc_now_iso())
    record_change(db, store, subject_id=qid, subject_type="question", kind="question_" + state,
                  event_id=f"{qid}:{revision}", refs=draft.origin_refs)
    return store.question(db, qid)


def transition(db, store, old, action, *, until="", question=None):
    states = {"snooze": "snoozed", "resume": "tracking", "resolve": "resolved",
              "stop": "stopped", "reopen": "tracking", "edit": old["tracking_state"]}
    state = old["tracking_state"]
    if action == "snooze" and timestamp(until) <= timestamp(utc_now_iso()):
        raise ValueError("请提供未来的提醒时间")
    if action == "resume" and state != "snoozed":
        raise Conflict("当前问题未暂缓")
    if (state in ("stopped", "resolved")) != (action == "reopen") and action != "edit":
        raise Conflict("请核对问题当前跟踪状态")
    if action == "edit":
        if not question:
            raise ValueError("请提供完整问题")
        until = old["snoozed_until"]
    else:
        question = QuestionDraft(**{k: question_view(old)[k] for k in QuestionDraft.model_fields})
    updated = _write(db, store, question, old=old, state=states[action], until=until if states[action] == "snoozed" else "")
    from . import followups
    if action in {"stop","resolve"} or old["content_revision"] != updated["content_revision"]:
        followups.stop(db, store, old["question_id"])
        from .discovery import forget
        forget(db,store,old["question_id"])
    elif action in {"resume", "snooze"}:
        from . import inquiry
        inquiry.reschedule(db, store, updated, timestamp(until) if action == "snooze" else 0)
        if action == "snooze":
            from .question_execution import close
            close(db,store,qid=old["question_id"])
        followups.mark(db, store, qid=old["question_id"])
    return updated


def last_check(db, store, qid):
    return store.one(db, "research_route_decisions",
                     "question_id=? AND continuation_id='' ORDER BY sequence DESC LIMIT 1", qid, required=False)


def selected_materials(q, data):
    origins = set(json.loads(q["origin_refs"]))
    linked = {m["input_id"] for m in data.values()
              if m["question_id"] == q["question_id"] or m["input_id"] in origins}
    for m in data.values():
        if m["input_id"] in linked and m["source_type"] == "reference":
            linked.update(m["depends"])
    superseded = {m["supersedes_id"] for m in data.values()
                  if m["input_id"] in linked and m["source_type"] != "withdraw"}
    return [m for k, m in data.items() if k in linked and k not in superseded and m["source_type"] != "withdraw"]


def evaluate_question(db, store, q, before=None):
    """Run the same relevance filter for checks and final approval, without appending an event."""
    candidates = selected_materials(q, materials(db, store))
    body = evaluate_recheck(Recheck.model_validate_json(q["revisit_when"]), candidates,
                            revision=q["content_revision"], previous=before)
    from .provenance import snapshot
    body["_snapshot"] = dict(reviews=snapshot(candidates), stale=[m["input_id"] for m in candidates if m["stale"]])
    return body


def check_question(db, store, q):
    previous = last_check(db, store, q["question_id"])
    before = json.loads(previous["body"]) if previous else None
    body = evaluate_question(db, store, q, before)
    if previous and previous["kind"] == "invalidate" and body["quality"] == "stale":
        return {**decision_view(previous), "skipped": "review_required"}
    saved, new = store.append_decision(
        db, question_id=q["question_id"], question_revision=q["content_revision"], body=body,
        kind="question_check", input_digest=body["input_digest"], rules_version=QUESTION_RULES,
    )
    if new and body.get("check_advice"):
        from . import check_experience
        check_experience.lock(db,store,q,body,saved)
    if new and (before or body["input_ids"]):
        publish_decision(db, store, saved, title=q["text"], previous=before)
    return {**decision_view(saved), "skipped": "" if new else "unchanged"}


def track(store, cmd: TrackQuestion, *, initial=False):
    req = cmd.model_dump()
    with store.transaction(write=True, initial_title=cmd.text if initial else "") as db:
        replay = prior(db, store.scope, cmd.operation_id, "track", req)
        if replay is not None:
            return replay
        require_version(0, cmd.expected_revision)
        q = _write(db, store, cmd, state="tracking")
        result = dict(question=question_view(q), decision=check_question(db, store, q))
        receipt(db, store.scope, cmd.operation_id, "track", req, result, question_id=q["question_id"])
        return result


def act(store, qid, cmd: QuestionAction):
    follow_fields = {"preview_digest", "follow_revision", "option_id"}
    fields = {k for k in follow_fields if getattr(cmd, k) is not None}
    expected = {"start_follow": {"preview_digest"}, "end_follow": {"follow_revision"},
                "select_evidence": follow_fields}
    if fields != expected.get(cmd.action, set()):
        raise ValueError("请核对当前跟踪条件")
    req = dict(question_id=qid, **cmd.model_dump(exclude=follow_fields-fields))
    with store.transaction(write=True) as db:
        replay = prior(db, store.scope, cmd.operation_id, "question_action", req)
        if replay is not None:
            return replay
        q = store.question(db, qid)
        require_version(q["revision"], cmd.expected_revision)
        result = {}
        if cmd.action in {"start_follow", "end_follow"}:
            from . import followups
            result["follow_revision"] = followups.action(db, store, q, cmd)
        elif cmd.action == "select_evidence":
            from .follow_review import select_evidence
            result["follow_revision"] = select_evidence(db, store, q, cmd)
        elif cmd.action in {"delivered", "adopt", "not_adopted", "validation_failed", "validation_passed"}:
            decision = store.decision(db, cmd.decision_id)
            if decision["question_id"] != qid:
                raise LookupError("判断不属于本问题")
            result["method_event"] = dict(stage=cmd.action, decision_id=cmd.decision_id,
                                          rules_version=decision["rules_version"], note=cmd.note,
                                          recorded_at=utc_now_iso(), efficacy_verified=False)
        elif cmd.action != "recheck":
            q = transition(db, store, q, cmd.action, until=cmd.until, question=cmd.question)
        if cmd.action in {"recheck", "edit", "reopen"} and q["tracking_state"] not in {"stopped", "resolved"}:
            result["decision"] = check_question(db, store, q)
        result["question"] = question_view(q)
        receipt(db, store.scope, cmd.operation_id, "question_action", req, result, question_id=qid,
                decision_id=cmd.decision_id)
        return result


def list_questions(store, *, cursor=0, limit=25, state=""):
    with store.transaction() as db:
        rows = db.execute(
            f"""WITH latest AS (SELECT max(sequence) seq FROM research_questions WHERE {SCOPE_WHERE} GROUP BY question_id)
                SELECT q.* FROM research_questions q JOIN latest ON q.sequence=latest.seq
                WHERE (?=0 OR q.sequence<?) AND (?='' OR q.tracking_state=?) ORDER BY q.sequence DESC LIMIT ?""",
            (*store.scope, cursor, cursor, state, state, limit+1),
        ).fetchall()
        result = []
        for q in rows[:limit]:
            current = last_check(db, store, q["question_id"])
            result.append({**question_view(q), "decision": decision_view(current, compact=True) if current else None})
        return {"items": result, "next_cursor": rows[limit-1]["sequence"] if len(rows) > limit else None}


def detail(store, qid):
    with store.transaction() as db:
        q = store.question(db, qid)
        current = last_check(db, store, qid)
        versions = db.execute(f"SELECT * FROM research_questions WHERE {SCOPE_WHERE} AND question_id=? "
                              "ORDER BY revision DESC", (*store.scope, qid))
        methods = db.execute(f"SELECT response_ref FROM research_continuation_ops WHERE {SCOPE_WHERE} "
                             "AND question_id=? AND kind IN ('question_action','method_check') AND decision_id<>'' ORDER BY sequence",
                             (*store.scope, qid))
        from .schema import schema_version
        from .discovery import pending
        proposed = pending(db, store, q) if schema_version(db) >= 29 else 0
        from . import followups, question_execution
        return dict(question=question_view(q), proposed=proposed, versions=[question_view(v) for v in versions],
                    **followups.detail(db, store, q),
                    **question_execution.for_question(db,store,qid),
                    decision=decision_view(current) if current else None,
                    method_events=[r["method_event"] for m in methods if "method_event" in (r := json.loads(m[0]))])


def changes(store, *, after=0, through=0, limit=100, replay=False):
    """Keyset over a fixed upper bound. Replay committed facts, never interpret derived text."""
    with store.transaction(write=replay) as db:
        if not through:
            through = db.execute(f"SELECT coalesce(max(rowid),0) FROM research_change_events WHERE {SCOPE_WHERE}",
                                 store.scope).fetchone()[0]
        if replay:
            rebuild(db, store)
            last = store.one(db, "research_continuation_ops", "kind='replay' ORDER BY sequence DESC LIMIT 1",
                             required=False, columns="response_ref")
            after = json.loads(last["response_ref"])["after"] if last else 0
        rows = db.execute(f"SELECT rowid AS seq,change_id,change_type,subject_id,subject_type,occurred_at "
                          f"FROM research_change_events WHERE {SCOPE_WHERE} AND rowid>? AND rowid<=? "
                          "ORDER BY rowid LIMIT ?", (*store.scope, after, through, limit+1)).fetchall()
        items = [dict(r) for r in rows[:limit]]
        cursor = items[-1]["seq"] if items else after
        if replay and items:
            from .replay import reproduce
            for item in items:
                if item["subject_type"] == "route_decision":
                    row = store.one(db, "research_route_decisions", "decision_id=?", item["subject_id"], required=False)
                    if row:
                        item["replay"] = reproduce(store, db, row)
            # Material changes and impacts are atomic. Rebuild only missing projections,
            # never submit a new action because of a replayed receipt or model summary.
            receipt(db, store.scope, "@replay:" + str(cursor), "replay", digest(items), {"after": cursor})
        return dict(items=items, after=cursor, through=through, has_more=len(rows) > limit)
