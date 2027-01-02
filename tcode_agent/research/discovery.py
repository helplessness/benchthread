"""Consent-bound tracking. A discovery is a suggestion with sources, never an executable plan."""

from __future__ import annotations

import json
import time
from itertools import islice
from typing import Literal

from pydantic import Field

from . import wake
from . import discovery_sources as sources, questions
from .autonomy import Blocked
from .config import load_research_settings
from .decision_materials import materials
from .decision_models import Count, Key, QuestionDraft, Write
from .decision_schema import SCOPE_WHERE
from .decision_store import Conflict, digest, insert, prior, receipt, require_version, uid
from .discovery_match import combine, recurring_issue
from .models import canonical_json, utc_now_iso
from .notifications import publish

DAY = 86400
DENIALS = {
    "unrelated": "不相关",
    "conditions": "条件不符",
    "duplicate": "已有记录",
    "low_value": "暂不值得验证",
}


class Check(Write):
    question_id: Key


class Subscription(Write):
    question_id: Key
    question_revision: Count
    enabled: bool = Field(strict=True)
    workspace: bool = Field(default=False, strict=True)
    category: str = Field(default="", max_length=40)
    days: Literal[1, 3, 7] = 7
    confirm: bool = Field(default=False, strict=True)
    confirm_public: bool = Field(default=False, strict=True)


class Choose(Write):
    finding_id: Key
    action: Literal["track", "dismiss"]
    reason: Literal["unrelated", "conditions", "duplicate", "low_value"] = "low_value"


def _read(db, s):
    row = s.one(db, "research_subscriptions", "1", required=False)
    if row:
        return {**row, "config": json.loads(row["config"]), "cursor": json.loads(row["cursor"])}
    return dict(revision=0, config={}, binding="", cursor={}, last_check=0)


def _save(db, s, state):
    fields = {k: state[k] for k in ("revision", "binding", "last_check")}
    fields.update(
        config=canonical_json(state["config"]), cursor=canonical_json(state["cursor"]), updated_at=utc_now_iso()
    )
    db.execute(f"DELETE FROM research_subscriptions WHERE {SCOPE_WHERE}", s.scope)
    insert(db, "research_subscriptions", s.scope, **fields)


def forget(db, s, qid):
    """A stop or a substantive edit ends authority, including in-flight results. Reopening never restores it."""
    state = _read(db, s)
    if state["config"].pop(qid, None):
        state["revision"] += 1
        state["cursor"].pop(qid, None)
        _save(db, s, state)
        if not state["config"]:
            from ..server.research_authority import unregister

            unregister(s, "discovery")


def _access(s, background=False):
    from ..server import research_authority as authority, research_access

    identity = authority.binding(s, discovery=True)
    control = authority.account_for(s)
    cfg, revision, _, grants = control.preferences()
    project = next((p for p in cfg.projects if (p.workspace_id, p.research_id) == s.scope[2:]), None)
    access = dict(identity=identity, control=control, cfg=cfg, revision=revision, project=project)
    if not background:
        return access
    if not project or cfg.frequency == "never":
        raise Blocked("请先在自主研究中选择此课题并启用")
    _, grant = research_access.validate_project(control, project, grants)
    access.update(
        identity=digest([identity, grant.get("cycle"), grants.get("model_revision")]),
        model=grants["model_revision"],
    )
    return access


def _active(db, s, q, *, auto):
    if q["tracking_state"] != "tracking":
        raise Blocked("请先恢复问题跟踪")
    policy = s.policy(db, required=False) or {}
    if auto and (policy.get("phase") == "user_paused" or policy.get("status") == "stopped"):
        raise Blocked("当前课题已暂停或停止")


def _records(db, s, q):
    data = materials(db, s)

    # No generated answers, previews, withdrawn records, or unverifiable links.
    def valid(m):
        return (
            not m["stale"]
            and m["source_type"] in {"fact", "paired_count", "batch", "goal"}
            and not m.get("source_issue")
            and not (m.get("batch") or {}).get("issues")
        )

    selected = [m["input_id"] for m in questions.selected_materials(q, data) if valid(m)]
    rows = {k: sources.project_source(m, data.get(m.get("baseline_id"))) for k, m in data.items() if valid(m)}
    return rows, selected


def subscribe(s, cmd: Subscription):
    from ..server import research_authority as authority

    req = cmd.model_dump()
    if cmd.enabled:
        if not cmd.confirm or (cmd.category and not cmd.confirm_public):
            raise PermissionError("请确认检查范围及订阅来源")
        if cmd.category and cmd.category not in sources.FEEDS:
            raise ValueError("请选择支持的学科")
        if cmd.workspace and not load_research_settings().knowledge_links_active:
            raise PermissionError("此工作区未开放知识检索")
        access = _access(s, True)
    with s.transaction(write=True) as db:
        if old := prior(db, s.scope, cmd.operation_id, "subscription", req):
            return old
        state, qid = _read(db, s), cmd.question_id
        require_version(state["revision"], cmd.expected_revision)
        q = s.question(db, qid)
        require_version(q["revision"], cmd.question_revision)
        if cmd.enabled:
            _active(db, s, q, auto=True)
            if _access(s, True)["identity"] != access["identity"]:
                raise Conflict("授权已变化，请重新确认")
            if state["binding"] != access["identity"]:
                state.update(binding=access["identity"], config={}, cursor={})
            if len(state["config"]) >= 32 and qid not in state["config"]:
                raise Conflict("请先结束不再需要的跟踪")
            rows, selected = _records(db, s, q)
            if not selected:
                raise Conflict("请先在问题下选一条可核对的原始材料")
            state["config"][qid] = dict(
                content=q["content_revision"],
                scope_id=uid("source"),
                days=cmd.days,
                category=cmd.category,
                workspace=cmd.workspace,
            )
            state["cursor"][qid] = dict(
                anchors=selected, known=list({v["signature"] for v in rows.values()}), turn=0, last=0
            )
        else:
            state["config"].pop(qid, None)
            state["cursor"].pop(qid, None)
        state["revision"] += 1
        if cmd.enabled:
            authority.register(s, "discovery")
            if _access(s, True)["identity"] != access["identity"]:
                raise Conflict("授权已经改变，请重新选择范围")
        elif not state["config"]:
            authority.unregister(s, "discovery")
        _save(db, s, state)
        wake.stage(db, "subscription", s.scope, state["revision"])
        result = dict(enabled=cmd.enabled, revision=state["revision"])
        receipt(db, s.scope, cmd.operation_id, "subscription", req, result, question_id=qid)
        return result


def _history(db, s, qid):
    rows = db.execute(
        f"SELECT * FROM research_discoveries WHERE {SCOPE_WHERE} "
        "AND json_extract(body,'$.question_id')=? ORDER BY sequence DESC",
        (*s.scope, qid),
    )
    for row in rows:
        yield dict(
            **json.loads(row["body"]), **{k: row[k] for k in ("finding_id", "state", "revision", "created_at")}
        )


def _stale(item, q, watch):
    if item["content"] != q["content_revision"] or q["tracking_state"] != "tracking":
        return True
    if item.get("scope_id") and item["scope_id"] != watch.get("scope_id"):
        return True
    if any(src["domain"] == "workspace" for src in item["sources"]):
        return not watch.get("workspace") or not load_research_settings().knowledge_links_active
    return False


def _grant(s):
    try:
        return _access(s, True)
    except (PermissionError, Conflict, LookupError, OSError):
        return None


def _parents_current(db, s, item):
    for key in item.get("parents", []):
        try:
            child = s.question(db, key)
        except LookupError:
            return False
        if child["content_revision"] != 1 or child["tracking_state"] != "tracking":
            return False
    return True


def _live_sources(item, records):
    return all(
        records.get(src["key"], {}).get("signature") == src["signature"]
        for src in item["sources"]
        if src["domain"] == "project"
    )


def pending(db, s, q):
    if q["tracking_state"] != "tracking":
        return 0
    items = [
        item
        for item in _history(db, s, q["question_id"])
        if item["state"] == "proposed" and item["content"] == q["content_revision"]
    ]
    if not items:
        return 0
    watch = {}
    if any(item["scope_id"] for item in items):
        state, grant = _read(db, s), _grant(s)
        if grant and grant["identity"] == state["binding"]:
            watch = state["config"].get(q["question_id"], {})
    records, _ = _records(db, s, q)
    return sum(
        not _stale(item, q, watch) and _live_sources(item, records) and _parents_current(db, s, item)
        for item in items
    )


def view(s, question_id):
    access = _grant(s)
    with s.transaction(review=True) as db:
        q, state = s.question(db, question_id), _read(db, s)
        cfg = state["config"].get(question_id, {})
        watch = cfg if access and access["identity"] == state["binding"] else {}
        cursor = state["cursor"].get(question_id, {})
        findings, records = [], None
        for item in _history(db, s, question_id):
            if records is None:
                records, _ = _records(db, s, q)
            item["inactive"] = (
                _stale(item, q, watch) or not _live_sources(item, records) or not _parents_current(db, s, item)
            )
            for src in item["sources"]:
                if src["domain"] == "workspace":
                    src.pop("key", None)
                    # A headline is source content too. Recheck access on explicit open.
                    src["source"] = "工作区原件"
                    if item["inactive"]:
                        src.update(source="工作区引用已停用", version="")
            findings.append(item)
            if len(findings) == 50:
                break
        status = cursor.get("status", "")
        if status == "checking" and time.time() >= cursor["last"] + 120:
            status = "interrupted"
        return dict(
            revision=state["revision"],
            question_revision=q["revision"],
            active=bool(watch),
            expired=bool(cfg and not watch),
            permitted=bool(access),
            categories=sources.FEEDS,
            local_available=load_research_settings().knowledge_links_active,
            paused=bool(access and access["cfg"].paused_until > time.time()),
            settings={k: watch[k] for k in ("days", "category", "workspace") if k in watch},
            last=cursor.get("last", 0),
            status=status,
            stats=cursor.get("stats", {}),
            items=findings,
            reasons=DENIALS,
        )


def workspace_original(s, finding_id):
    def verified():
        access = _access(s, True)
        with s.transaction(review=True) as db:
            row = s.one(db, "research_discoveries", "finding_id=? AND kind<>'history'", finding_id)
            body = json.loads(row["body"])
            q = s.question(db, body["question_id"])
            state = _read(db, s)
            watch = state["config"].get(q["question_id"], {})
            if (
                not watch.get("workspace")
                or state["binding"] != access["identity"]
                or _stale(body, q, watch)
                or not _live_sources(body, _records(db, s, q)[0])
            ):
                raise Conflict("原范围或材料已经变化，请重新核对")
            return next((src for src in body["sources"] if src["domain"] == "workspace"), None)

    source = verified()
    if not source:
        raise LookupError("没有可用的工作区原件")
    excerpt = sources.verify_knowledge(s, source)
    if verified() != source:
        raise Conflict("原范围或材料已经变化，请重新核对")
    return excerpt


def _commit(db, s, q, proposals, scope_id="", *, notify=True):
    qid, created, notify_ids = q["question_id"], [], []
    last = questions.last_check(db, s, qid)
    for item in proposals:
        signature = digest([qid, q["content_revision"], item["signature"]])
        if s.one(db, "research_discoveries", "signature=?", signature, required=False):
            continue
        now, key = utc_now_iso(), uid("lead")
        # Keep one visible relationship if the retrospective pass finished first.
        # Its original reminder (including read/snooze state and channel restrictions)
        # points to this question without publishing an additional event.
        previous = s.one(db, "research_discoveries",
                         "kind='history' AND state<>'stale' AND json_extract(body,'$.relation')=?",
                         item["signature"],required=False)
        state = "proposed"
        if not previous:
            notify_ids.append(key)
        else:
            saved = json.loads(previous["body"])
            if saved.get("tracked"):
                state = "tracked"
            elif previous["state"] in ("incorrect", "ignored", "known"):
                state = "dismissed"
            db.execute(f"""UPDATE research_discoveries SET body=json_set(body,'$.linked_finding',?,
                           '$.linked_question',?) WHERE {SCOPE_WHERE} AND finding_id=?""",
                       (key,qid,*s.scope,previous["finding_id"]))
        body = dict(
            **item,
            question_id=qid,
            content=q["content_revision"],
            scope_id=scope_id,
            previous_decision=(last or {}).get("decision_id", ""),
            **({"tracked":saved["tracked"]} if state=="tracked" else {}),
        )
        insert(
            db,
            "research_discoveries",
            s.scope,
            finding_id=key,
            signature=signature,
            kind=item["kind"],
            revision=1,
            state=state,
            body=canonical_json(body),
            created_at=now,
            updated_at=now,
        )
        created.append(key)
    if notify_ids and notify:
        # The verified fact is receipt of a changed source. Do not claim its scientific validity.
        publish(
            db,
            s,
            dict(
                kind="evidence",
                event_id=digest(notify_ids),
                question_id=qid,
                verified=True,
                committed=True,
                important=True,
                refs=notify_ids,
                title=q["text"][:120],
                facts=notify_ids,
                summary=f"有 {len(notify_ids)} 条新线索待核对",
                reason="请在问题里对照原始材料，采纳只会新增跟踪问题。",
            ),
        )
    return created


def _prior_signatures(db, s, q):
    return {x["signature"] for x in _history(db, s, q["question_id"]) if x["content"] == q["content_revision"]}


def check(s, cmd: Check):
    """Explicit one-time project-only comparison. Never opens the network or enables a subscription."""
    access = _access(s)
    req = cmd.model_dump()
    with s.transaction(write=True) as db:
        if old := prior(db, s.scope, cmd.operation_id, "local_comparison", req):
            return old
        q = s.question(db, cmd.question_id)
        require_version(q["revision"], cmd.expected_revision)
        _active(db, s, q, auto=False)
        rows, selected = _records(db, s, q)
        if not selected:
            raise Conflict("还没有可以对照的原始材料")
        items, stats = combine(
            q["text"], [rows[k] for k in selected], rows.values(), prior=_prior_signatures(db, s, q)
        )
        if access["identity"] != _access(s)["identity"]:
            raise Conflict("当前权限已改变")
        created = _commit(db, s, q, items)
        result = dict(created=created, stats=stats)
        receipt(db, s.scope, cmd.operation_id, "local_comparison", req, result, question_id=q["question_id"])
        return result


def choose(s, cmd: Choose):
    req = cmd.model_dump()
    with s.transaction(write=True) as db:
        if old := prior(db, s.scope, cmd.operation_id, "lead_review", req):
            return old
        row = s.one(db, "research_discoveries", "finding_id=? AND kind<>'history'", cmd.finding_id)
        require_version(row["revision"], cmd.expected_revision)
        if row["state"] != "proposed":
            raise Conflict("这条线索已经处理")
        data = json.loads(row["body"])
        q = s.question(db, data["question_id"])
        tracked = ""
        if cmd.action == "track":
            access = _access(s, bool(data["scope_id"]))
            state = _read(db, s)
            watch = state["config"].get(q["question_id"], {}) if state["binding"] == access["identity"] else {}
            if _stale(data, q, watch) or not _parents_current(db, s, data):
                raise Conflict("问题或订阅已经变化，请重新核对")
            rows, _ = _records(db, s, q)
            refs = []
            for src in data["sources"]:
                if src["domain"] == "project":
                    item = rows.get(src["key"])
                    if not item or item["signature"] != src["signature"]:
                        raise Conflict("原始材料已改变，请重新核对")
                    refs.append(src["key"])
                    if item.get("baseline_id") and item["baseline_id"] not in refs:
                        refs.append(item["baseline_id"])
                elif src["domain"] == "workspace":
                    sources.verify_knowledge(s, src)
            draft = QuestionDraft(
                text=data["title"],
                purpose=data["impact"],
                origin_refs=refs,
                missing_info=data["check"] + data["stop"],
            )
            child = questions._write(db, s, draft, state="tracking")
            tracked = child["question_id"]
            questions.check_question(db, s, child)
            data["tracked"] = tracked
        else:
            data["reason"] = cmd.reason
        result = dict(state="tracked" if tracked else "dismissed", tracked=tracked)
        db.execute(
            f"UPDATE research_discoveries SET state=?,revision=revision+1,body=?,updated_at=? "
            f"WHERE {SCOPE_WHERE} AND finding_id=?",
            (result["state"], canonical_json(data), utc_now_iso(), *s.scope, cmd.finding_id),
        )
        if tracked and data["kind"] in {"contrast", "measured"}:
            # At most one optional joint check in the original card. No additional
            # bell notification, no new subscription and no automatic execution.
            history = _history(db, s, q["question_id"])
            recent = (
                lead
                for lead in history
                if lead["scope_id"] == data["scope_id"]
                and lead["kind"] == data["kind"]
                and lead["state"] == "tracked"
            )
            relevant = (
                lead
                for lead in islice(recent, 50)
                if not _stale(lead, q, watch)
                and _live_sources(lead, rows)
                and _parents_current(db, s, {"parents": [lead["tracked"]]})
            )
            pattern = recurring_issue(relevant, rows)
            if pattern:
                _commit(db, s, q, [pattern], data["scope_id"], notify=False)
        receipt(db, s.scope, cmd.operation_id, "lead_review", req, result, question_id=q["question_id"])
        return result


def sweep(s, now=None):
    from .discovery_watch import run

    return run(s, time.time if now is None else lambda: now)
