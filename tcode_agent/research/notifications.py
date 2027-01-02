"""Research change projection. No text stream, model completion or tool progress is an event."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import Field

from . import wake
from .decision_models import Count, Write
from .decision_schema import SCOPE_WHERE
from .decision_store import Conflict, DecisionStore, digest, insert, prior, receipt, require_version, root_key, uid
from .episode_store import ResearchDerivationStore
from .models import canonical_json, utc_now_iso
from .schema import schema_version
from .store import ResearchEventStore

ALLOWED = {"evidence", "decision", "withdrawal", "approval", "status", "budget", "history"}


def timestamp(value: str) -> float:
    if not value:
        return 0
    date = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not date.tzinfo:
        raise ValueError("时间需要包含时区")
    return date.timestamp()


def due_soon(deadline, now: float) -> bool:
    return bool(deadline and 0 < deadline - now <= 3600)


def level_for(event: dict, now: float) -> tuple[int, bool]:
    if event.get("kind") not in ALLOWED or not event.get("committed") or not event.get("event_id"):
        return 0, False
    if event.get("derived"):
        return 0, False
    if event.get("kind") == "history":
        # A verified source does not verify a hypothesis. Review suggestions
        # cannot inherit deadlines or become urgent approvals.
        checked = event.get("sources_checked", event.get("source_checked"))
        return (2 if checked and event.get("important") else 1), False
    if not event.get("verified"):
        return 1, False
    imminent = due_soon(event.get("deadline"), now)
    if event.get("action_id") and event.get("pending") and (event.get("blocking") or imminent):
        return 4, imminent
    if event["kind"] == "withdrawal" or event.get("counter") or event.get("changes_choice"):
        return 3, imminent
    return (2 if event.get("important") else 1), False


def record_change(db, store, *, subject_id, subject_type, event_id, kind, reason="", refs=()):
    """Write to the existing project history with a stable identity including the owner."""
    return ResearchDerivationStore.append_change(
        connection=db, research_id=store.research_id, change_type=kind,
        subject_type=subject_type, subject_id=subject_id, actor_id=store.user_id,
        reason=reason, evidence_ids=list(refs), idempotency_key=digest([store.scope, event_id, kind]),
        **store.owner,
    )


def publish(db, store, event: dict, *, now=None):
    """Stage a recoverable change before projecting. Never resubmit research on projection failure."""
    now = now or utc_now_iso()
    level, _ = level_for(event, timestamp(now))
    if not level:
        return None
    key = "@event:" + digest([event["kind"], event["event_id"]])
    seen = store.one(db, "research_continuation_ops", "operation_id=?", key, required=False)
    if seen and seen["state"] == "recorded":
        return None
    stream = _merge_key(event)
    if not seen:
        receipt(db, store.scope, key, "change", event["event_id"], dict(event=event, now=now),
                question_id=event.get("question_id", ""), decision_id=event.get("decision_id", ""), round_key=stream)
        db.execute(f"UPDATE research_continuation_ops SET state='rebuild' WHERE {SCOPE_WHERE} AND operation_id=?",
                   (*store.scope, key))
    # Drain this stream in commit order. Never let a retried, older event
    # replace a newer one or carry a stale approval back into the inbox.
    return _drain(db, store, stream).get(key)


def _merge_key(event):
    if event.get("kind") == "history":
        return "history:" + event["finding_id"]
    if event.get("action_id"):
        return "action:" + event["action_id"]
    if event.get("question_id"):
        return "question:" + event["question_id"]
    return "route:" + event["route_id"]


def _apply(db, store, key, event, now):
    level, urgent = level_for(event, timestamp(now))
    db.execute("SAVEPOINT research_card")
    try:
        result = _project(db, store, event, level, urgent, now)
    except Exception:
        db.execute("ROLLBACK TO research_card")
        return None
    finally:
        db.execute("RELEASE research_card")
    db.execute(f"UPDATE research_continuation_ops SET state='recorded',response_ref=? WHERE {SCOPE_WHERE} AND operation_id=?",
               (canonical_json({"notice_id": result}), *store.scope, key))
    return result


def _drain(db, store, stream=None):
    clause = " AND round_key IN ('', ?)" if stream else ""
    rows = db.execute(f"SELECT operation_id,response_ref FROM research_continuation_ops WHERE {SCOPE_WHERE} "
                      f"AND kind='change' AND state='rebuild'{clause} ORDER BY sequence LIMIT 100",
                      (*store.scope, stream) if stream else store.scope).fetchall()
    repaired, blocked = {}, set()
    for key, payload in rows:
        change = json.loads(payload)
        sub = _merge_key(change["event"])
        if sub in blocked or (stream and sub != stream):
            continue
        notice_id = _apply(db, store, key, **change)
        if not notice_id:
            blocked.add(sub)
        else:
            repaired[key] = notice_id
    return repaired


def rebuild(db, store):
    return len(_drain(db, store))


def _project(db, store, event, level, urgent, now):
    qid = event.get("question_id", "")
    decision_id, action_id = event.get("decision_id", ""), event.get("action_id", "")
    merge_key = _merge_key(event)
    last = store.one(db, "research_notices", "merge_key=?", merge_key, required=False)
    # Wall time can change priority without being a new fact or a new read version.
    base_level, _ = level_for(event, event.get("deadline") or 0)
    signature = digest([event["facts"], base_level, False, event.get("deadline"), event.get("pending", False)])
    if last and last["signature"] == signature:
        return last["notice_id"]
    notice_id = last["notice_id"] if last else uid("notice")
    version = last["version"] + 1 if last else 1
    body = {k: event[k] for k in ("title", "summary", "reason", "deadline", "refs", "previous", "kind",
                                   "original_channel", "session_id", "goal_id", "route_action",
                                   "finding_id", "source_checked", "sources_checked", "scientific_status") if k in event}
    body.update(urgent=urgent, important=level >= 2, verified=bool(event.get("verified")))
    history = {**body, "decision_id": decision_id, "level": level, "version": version, "created_at": now}
    seq = receipt(db, store.scope, f"@notice:{notice_id}:{version}", "notice", signature, history,
                  round_key=notice_id, decision_id=decision_id, question_id=qid)
    fields = dict(question_id=qid, decision_id=decision_id, version=version, level=level,
                  reason=str(event.get("reason", "")), action_id=action_id, pending=int(bool(event.get("pending"))),
                  signature=signature, body=canonical_json(body), watermark=seq, updated_at=now)
    if last:
        # A meaningful new version ends a one-change snooze or a duplicate flag.
        # Ordinary reads, time-based preferences and the scientific record are untouched.
        db.execute(f"""UPDATE research_notice_state SET revision=revision+1,
                     snoozed_until=CASE WHEN snoozed_until='next_change' THEN '' ELSE snoozed_until END,
                     feedback=CASE WHEN feedback='duplicate' THEN '' ELSE feedback END
                     WHERE {SCOPE_WHERE} AND notice_id=? AND recipient=?
                     AND (snoozed_until='next_change' OR feedback='duplicate')""",
                   (*store.scope, notice_id, store.user_id))
        db.execute("UPDATE research_notices SET " + ",".join(f"{k}=?" for k in fields) +
                   f" WHERE {SCOPE_WHERE} AND notice_id=?", (*fields.values(), *store.scope, notice_id))
    else:
        insert(db, "research_notices", store.scope, notice_id=notice_id, merge_key=merge_key, **fields)
    wake.stage(db, "notice", store.scope, seq)
    return notice_id


def publish_decision(db, store, row, *, title, previous=None):
    body = json.loads(row["body"])
    question_id = row["question_id"]
    reason = body["reason_codes"][0]
    invalid = body["quality"] == "stale"
    facts = {k: body.get(k) for k in ("action", "outcome", "quality", "reason_codes", "required_information",
                                        "target", "observation", "input_ids", "review")}
    event = dict(kind="withdrawal" if invalid else "decision", event_id=row["decision_id"],
                 committed=True, verified=True, title=title, summary=body["summary"], facts=facts,
                 question_id=question_id, route_id=row["round_key"], decision_id=row["decision_id"],
                 refs=body.get("input_ids", []), reason=reason, important=True,
                 changes_choice=bool(previous and previous.get("action") != body["action"]),
                 counter=any(h["relation"] == "contradicts" for h in body.get("effects", [])),
                 previous=(previous or {}).get("summary", ""), route_action=body.get("action", ""))
    record_change(db, store, subject_id=row["decision_id"], subject_type="route_decision",
                  event_id=row["decision_id"], kind=row["kind"], reason=reason, refs=event["refs"])
    return publish(db, store, event)


class NoticeAction(Write):
    action: Literal["read", "snooze", "until_change", "resume", "stop", "feedback"]
    version: int = Field(ge=1, strict=True)
    until: str = Field(default="", max_length=50)
    feedback: Literal["", "duplicate", "frequent", "irrelevant", "incorrect"] = ""
    question_revision: Count = 0


class ReadAll(Write):
    expected_revision: Count = 0
    research_id: str = Field(default="", max_length=200)
    watermark: int = Field(ge=0, strict=True)


_EXECUTION_LABEL = {
    "pending": "待你确认", "waiting_goal": "等待目标交接", "deferred": "已暂缓",
    "approved": "已同意", "reserved": "已预留", "prepared": "已准备", "linked": "已关联",
    "ready": "待启动", "dispatched": "执行中", "uncertain": "原号待核对",
    "rejected": "已拒绝", "withdrawn": "已撤销", "void": "未启动",
}


def _question_streams(items):
    """Coalesce only R13/R15 views. A pending approval keeps its own read and action IDs."""
    winners = {}
    for item in items:
        if not item["question_id"] or item.get("original_channel") not in {"follow_review", "research_execution"}:
            continue
        k = item["research_id"], item["question_id"]
        # Rows arrive newest first. A still-open approval must never disappear
        # because of a background update or a read of an earlier version.
        if k not in winners or item["pending"] and not winners[k]["pending"]:
            winners[k] = item
    return [item for item in items if item.get("original_channel") not in {"follow_review", "research_execution"}
            or not item["question_id"] or item is winners[(item["research_id"], item["question_id"])]]


class NoticeInbox:
    def __init__(self, *, tenant_id, user_id, workspace_id, workdir):
        self.owner = tenant_id, user_id, workspace_id
        self.workdir = workdir

    def _select(self, db, research_id="", notice_id="", *, now, time_zone="UTC", for_brief=False):
        filters, params = [], []
        for key, value in (("research_id", research_id), ("notice_id", notice_id)):
            if value:
                filters.append(f"n.{key}=?")
                params.append(value)
        where = (" AND " + " AND ".join(filters)) if filters else ""
        modern = schema_version(db) >= 29
        state = "e.state" if modern else "NULL"
        join = """LEFT JOIN research_execution_offers e ON e.offer_id=n.action_id AND e.notice_id=n.notice_id
                  AND e.tenant_id=n.tenant_id AND e.user_id=n.user_id AND e.workspace_id=n.workspace_id
                  AND e.research_id=n.research_id""" if modern else ""
        rows = db.execute(
            f"""SELECT n.*,s.read_version,s.revision AS state_revision,s.snoozed_until,s.feedback,
                      q.tracking_state,q.snoozed_until AS question_until,q.revision AS question_revision,
                      {state} AS execution_state
               FROM research_notices n {join} JOIN research_projects p ON p.research_id=n.research_id
               AND p.tenant_id=n.tenant_id AND p.user_id=n.user_id AND p.workspace_id=n.workspace_id
               JOIN research_continuation_ops binding ON binding.research_id=n.research_id
               AND binding.tenant_id=n.tenant_id AND binding.user_id=n.user_id AND binding.workspace_id=n.workspace_id
               AND binding.operation_id='@root' AND binding.binding_digest=?
               LEFT JOIN research_notice_state s ON s.notice_id=n.notice_id AND s.recipient=n.user_id
               LEFT JOIN research_questions q ON q.sequence=(
                   SELECT sequence FROM research_questions q2 WHERE q2.tenant_id=n.tenant_id AND q2.user_id=n.user_id
                   AND q2.workspace_id=n.workspace_id AND q2.research_id=n.research_id AND q2.question_id=n.question_id
                   ORDER BY revision DESC LIMIT 1)
               WHERE n.tenant_id=? AND n.user_id=? AND n.workspace_id=? AND p.status<>'archived'"""
            + where + " ORDER BY n.watermark DESC", (root_key(self.workdir), *self.owner, *params),
        )
        zone = ZoneInfo(time_zone)
        today = datetime.fromtimestamp(now, zone).date()
        result = []
        for raw in rows:
            r = dict(raw)
            body = json.loads(r["body"])
            until_change = r["snoozed_until"] == "next_change"
            if until_change:
                r["snoozed_until"] = ""
            quiet = (until_change or r["tracking_state"] in ("stopped", "resolved") or
                     timestamp(r["question_until"]) > now or timestamp(r["snoozed_until"]) > now or
                     r["feedback"] in {"irrelevant", "duplicate"})
            item = {k: r[k] for k in ("notice_id", "version", "watermark", "research_id", "question_id",
                                      "question_revision", "decision_id", "action_id", "level", "reason",
                                      "updated_at", "snoozed_until", "feedback")}
            item.update(body, read_version=r["read_version"] or 0, state_revision=r["state_revision"] or 0,
                        unread=(r["read_version"] or 0) < r["version"], pending=bool(r["pending"]),
                        muted=quiet, until_change=until_change, today=datetime.fromtimestamp(timestamp(r["updated_at"]), zone).date() == today)
            if item.get("original_channel") == "research_execution" and item.get("kind") == "approval":
                state = r["execution_state"]
                label = _EXECUTION_LABEL.get(state, "已失效")
                item["title"] = item["title"].rsplit(" · ", 1)[0] + " · " + label
                if state not in ("pending", "waiting_goal", "uncertain"):
                    item.update(pending=False, urgent=False, level=1, important=False)
                if state == "uncertain":
                    item["summary"] = "本次受理状态未确认，请按原运行号核对。"
            if item.get("deadline"):
                imminent = due_soon(item["deadline"], now)
                if (imminent and item["pending"] and item["action_id"]
                        and body.get("verified", item["level"] >= 2)):
                    item.update(important=True, level=4)
                item["urgent"] = imminent and item["level"] >= 3
            if item["pending"] and item.get("original_channel") == "human_review":
                from ..runtime.shared_tracker import SharedTracker
                row = SharedTracker.get_review(review_id=item["action_id"], workdir=self.workdir)
                data = (row or {}).get("review_data") or {}
                grant = data.get("goal_tool_execution") or data.get("goal_computation") or {}
                if (not row or row["status"] != "pending_review" or data.get("session_id") != item["session_id"]
                        or grant.get("goal_id") != item["goal_id"] or
                        tuple(data.get(k) for k in ("tenant_id", "user_id", "workspace_id")) != self.owner):
                    item.update(pending=False, urgent=False, level=1, summary="该审批已不在待处理队列。")
            if item.get("kind") == "history":
                from .history_findings import notice
                store = DecisionStore(*self.owner, item["research_id"], self.workdir)
                if not notice(db, store, item, now, detail=bool(notice_id)):
                    continue
            if item.get("original_channel") in {"follow_review", "research_execution"} and item["question_id"]:
                from .inquiry_view import notice as follow_notice
                store = DecisionStore(*self.owner, item["research_id"], self.workdir)
                if not follow_notice(db, store, item, now, brief=for_brief):
                    continue
            result.append(item)
        return result

    def list(self, *, research_id="", notice_id="", cursor=0, limit=50, now=None, time_zone="UTC", for_brief=False):
        now = now if now is not None else datetime.now(timezone.utc).timestamp()
        db = ResearchEventStore.read_connection(self.workdir)
        items = []
        try:
            if db and schema_version(db) >= 28:
                db.execute("BEGIN")
                items = self._select(db, research_id, notice_id, now=now, time_zone=time_zone, for_brief=for_brief)
            if notice_id:
                if not items:
                    raise LookupError("科研动态不可用")
                item = items[0]
                rows = db.execute(f"SELECT response_ref FROM research_continuation_ops WHERE {SCOPE_WHERE} "
                                  "AND kind='notice' AND round_key=? ORDER BY sequence DESC",
                                  (*self.owner, item["research_id"], notice_id))
                analysis = item["decision_id"] and db.execute(
                    f"SELECT 1 FROM research_continuation_ops WHERE {SCOPE_WHERE} "
                    "AND kind='analysis' AND decision_id=? LIMIT 1",
                    (*self.owner, item["research_id"], item["decision_id"])).fetchone()
                return {**item, "has_analysis": bool(analysis), "history": [json.loads(r[0]) for r in rows]}
        finally:
            if db:
                db.close()
        items = _question_streams(items)
        active = [r for r in items if not r["muted"]]
        if for_brief:
            return [dict(r, workspace_id=self.owner[2]) for r in active if r["pending"] or (r["today"] and r["level"] >= 2)]
        page = [r for r in items if not cursor or r["watermark"] < cursor]
        limit = max(1, min(limit, 200))
        today = [r for r in active if r["today"] and r["level"] >= 2]
        return dict(items=page[:limit], next_cursor=page[limit-1]["watermark"] if len(page) > limit else None,
                    unread=sum(r["unread"] for r in active), pending=sum(r["pending"] for r in active),
                    snoozed=len(items)-len(active),
                    bell=sum(r["pending"] or (r["level"] >= 3 and r["unread"]) for r in active),
                    pending_actions=[r["action_id"] for r in active if r["pending"] and r["action_id"]],
                    watermark=items[0]["watermark"] if items else 0,
                    today=dict(count=len(today), items=sorted(today, key=lambda r: -r["level"])[:3]))

    def _mark(self, db, item, version):
        scope = (*self.owner, item["research_id"])
        db.execute("""INSERT INTO research_notice_state
                      (tenant_id,user_id,workspace_id,research_id,notice_id,recipient,read_version)
                      VALUES(?,?,?,?,?,?,?) ON CONFLICT DO UPDATE
                      SET read_version=max(read_version,excluded.read_version)""",
                   (*scope, item["notice_id"], self.owner[1], version))

    def action(self, notice_id, cmd: NoticeAction):
        item = self.list(notice_id=notice_id)
        store = DecisionStore(*self.owner, item["research_id"], self.workdir)
        request = dict(notice_id=notice_id, **cmd.model_dump())
        with store.transaction(write=True) as db:
            replay = prior(db, store.scope, cmd.operation_id, "notice_action", request)
            if replay is not None:
                return replay
            latest = store.one(db, "research_notices", "notice_id=?", notice_id)
            if cmd.version > latest["version"]:
                raise Conflict("请核对动态版本")
            if cmd.action == "read":
                self._mark(db, item, cmd.version)
            else:
                require_version(latest["version"], cmd.version)
                self._mark(db, item, 0)
                state = store.one(db, "research_notice_state", "notice_id=? AND recipient=?", notice_id, store.user_id)
                require_version(state["revision"], cmd.expected_revision)
                until, feedback = state["snoozed_until"], state["feedback"]
                if cmd.action == "stop":
                    from .questions import transition
                    current = store.question(db, latest["question_id"])
                    require_version(current["revision"], cmd.question_revision)
                    transition(db, store, current, "stop")
                elif cmd.action == "snooze":
                    if timestamp(cmd.until) <= timestamp(utc_now_iso()):
                        raise ValueError("请设置未来的提醒时间")
                    until = cmd.until
                elif cmd.action == "until_change":
                    until = "next_change"
                elif cmd.action == "resume":
                    until, feedback = "", ""
                elif cmd.action == "feedback":
                    if not cmd.feedback:
                        raise ValueError("请指定反馈")
                    feedback = cmd.feedback
                    if feedback == "incorrect":
                        record_change(db, store, subject_id=notice_id, subject_type="notice",
                                      event_id=cmd.operation_id, kind="review_requested", reason="用户要求核对判断")
                db.execute(f"UPDATE research_notice_state SET revision=revision+1,snoozed_until=?,feedback=? "
                           f"WHERE {SCOPE_WHERE} AND notice_id=? AND recipient=?",
                           (until, feedback, *store.scope, notice_id, store.user_id))
            result = dict(notice_id=notice_id, version=cmd.version, action=cmd.action)
            receipt(db, store.scope, cmd.operation_id, "notice_action", request, result)
            wake.stage(db, "notice", store.scope, cmd.operation_id)
            return result

    def read_all(self, cmd: ReadAll):
        db = ResearchEventStore.read_connection(self.workdir)
        if db is None:
            return {"marked": 0}
        db.close()
        marked = 0
        db = ResearchEventStore._connect(self.workdir)
        try:
            db.execute("BEGIN IMMEDIATE")
            now = datetime.now(timezone.utc).timestamp()
            items = self._select(db, cmd.research_id, now=now)
            operation_id = "@read:" + cmd.operation_id
            prior_op = db.execute("SELECT request_digest,response_ref FROM research_continuation_ops "
                                  "WHERE tenant_id=? AND user_id=? AND workspace_id=? AND operation_id=?",
                                  (*self.owner, operation_id)).fetchone()
            if prior_op:
                if prior_op["request_digest"] != digest(cmd.model_dump()):
                    raise Conflict("本次已读操作已用于其他版本")
                return json.loads(prior_op["response_ref"])
            if items and cmd.watermark > items[0]["watermark"]:
                raise Conflict("动态列表已变化，请刷新")
            for item in items:
                if item["muted"] or not item["unread"]:
                    continue
                version = item["version"]
                if item["watermark"] > cmd.watermark:
                    row = db.execute(f"SELECT response_ref FROM research_continuation_ops WHERE {SCOPE_WHERE} "
                                     "AND kind='notice' AND round_key=? AND sequence<=? ORDER BY sequence DESC LIMIT 1",
                                     (*self.owner, item["research_id"], item["notice_id"], cmd.watermark)).fetchone()
                    if not row:
                        continue
                    version = json.loads(row[0])["version"]
                if version > item["read_version"]:
                    self._mark(db, item, version)
                    marked += 1
            result = {"marked": marked, "watermark": cmd.watermark}
            if items:
                receipt(db, (*self.owner, items[0]["research_id"]), operation_id, "read_all", cmd.model_dump(), result)
            db.commit()
        finally:
            db.close()
        return result
