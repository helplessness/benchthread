"""Explicit, versioned consent for a single project's retrospective review."""

from __future__ import annotations

import logging
import sqlite3
import time
from pathlib import Path

from . import wake
from .autonomy import ACCOUNT, Blocked, next_check
from .config import load_research_settings
from .decision_schema import SCOPE_WHERE
from .decision_store import Conflict, digest, require_version, uid
from .delivery import channel
from .schema import schema_version

logger = logging.getLogger(__name__)
MAX_AGE = 600


def scope_key(obj):
    return digest([obj.workspace_id, obj.research_id])


def capabilities():
    from .followups import enabled

    settings = load_research_settings()
    return {
        "available": settings.history_available,
        "project": True,
        "chat": True,
        "knowledge": settings.knowledge_links_active,
        "inquiry": settings.history_available and all(enabled(k) for k in (13, 17, 19)),
        "challenge": enabled(18),
        "summary": enabled(20),
        "literature": all(enabled(k) for k in (13, 17, 19, 20, 21)),
        "parallel": enabled(22),
        "analysis": enabled(23),
        "report": enabled(24),
    }


def recipient_revision(h):
    return digest(["history-digest", h["binding"], h["generation"]])


def summary(control, cfg, grants):
    result = []
    for p in cfg.projects:
        h = grants.get(scope_key(p), {}).get("history")
        if h:
            result.append(
                {
                    "workspace_id": p.workspace_id,
                    "research_id": p.research_id,
                    "sources": h["sources"],
                    "model_sources": h["model_sources"],
                    "grant_revision": recipient_revision(h),
                    "granted_at": h["granted_at"],
                    "inquiry": h.get("inquiry") is True,
                }
            )
    return result


def recipients(control, cfg, grants):
    if not channel(cfg) or not (cfg.mode == "digest" or cfg.daily_digest):
        return []
    active = control.preferences()[3]
    result = []
    for p in cfg.projects:
        key = scope_key(p)
        h = active.get(key, {}).get("history")
        if h and grants.get(key, {}).get("history_revision") == recipient_revision(h):
            result.append(
                {
                    "workspace_id": p.workspace_id,
                    "research_id": p.research_id,
                    "grant_revision": recipient_revision(h),
                }
            )
    return result


def check_recipients(cmd, grants, active):
    """Bind the digest to the live source authorization in the reminder transaction."""
    cfg = cmd.settings
    if not channel(cfg) or not cmd.confirm or not (cfg.mode == "digest" or cfg.daily_digest):
        raise PermissionError("请先开启并确认简报")
    seen = set()
    for item in cmd.history_projects:
        key = scope_key(item)
        h = active.get(key, {}).get("history")
        recipient = grants.get(key, {})
        if (
            key in seen
            or not h
            or h["binding"] != recipient.get("binding")
            or item.grant_revision != recipient_revision(h)
            or recipient.get("history_revision") != item.grant_revision
        ):
            raise Conflict("回顾范围已变化，请重新确认简报")
        seen.add(key)


def confirmations(control, cmd, grants, *, now):
    """A preview reads authority and destination metadata only, never the historical corpus."""
    caps = capabilities()
    _, rev, _, _ = control.preferences()
    require_version(rev, cmd.expected_revision)
    if not caps["available"]:
        raise PermissionError("当前服务未开放历史回顾")
    previews = []
    for item in cmd.history_changes:
        key = scope_key(item)
        if key not in grants:
            raise LookupError("课题不在后台研究范围")
        if not all(caps.get(source) for source in item.sources):
            raise PermissionError("所选来源不可用，请调整范围")
        if item.inquiry and not caps["inquiry"]:
            raise Conflict("当前服务未开放多轮复核，请刷新范围")
        if item.digest:
            raise PermissionError("请在科研提醒中单独选择是否加入简报")
        if cmd.action == "preview":
            issued = int(now)
        else:
            try:
                issued = int(item.confirmation.split(".", 1)[0])
            except ValueError:
                raise Conflict("请先查看范围并确认") from None
        binding = grants[key]["binding"]
        signature = digest(
            [
                "history-v1",
                control.owner,
                binding,
                rev,
                caps,
                issued,
                cmd.model_revision,
                cmd.settings.normalized(),
                item.model_dump(exclude={"confirmation"}),
            ]
        )
        ticket = f"{issued}.{signature}"
        if cmd.action == "enable":
            if not cmd.confirm or item.confirmation != ticket or not 0 <= now - issued <= MAX_AGE:
                raise Conflict("范围、模型或设置已变化，请重新查看并确认")
            old = grants[key].get("history", {})
            same = (
                old.get("sources") == item.sources
                and old.get("model_sources") == item.model_sources
                and (old.get("model_revision") == cmd.model_revision)
                # Extending the stated purpose never changes a locked follow-up.
                # Withdrawing it must retire previous derived material.
                and (item.inquiry or not old.get("inquiry"))
            )
            grants[key] = {
                **grants[key],
                "history": {
                    "generation": old["generation"] if same else uid("history"),
                    "sources": item.sources,
                    "model_sources": item.model_sources,
                    "inquiry": item.inquiry,
                    "model_revision": cmd.model_revision,
                    "granted_at": now,
                    "confirmation": signature,
                    "binding": binding,
                },
            }
        previews.append(
            {
                "workspace_id": item.workspace_id,
                "research_id": item.research_id,
                "sources": item.sources,
                "model_sources": item.model_sources,
                "digest": item.digest,
                "inquiry": item.inquiry,
                "confirmation": ticket,
                "expires": issued + MAX_AGE,
            }
        )
    return previews


def approved(control, cfg, grants, project, grant, *, now=None, work=False):
    """Check both the project grant and the more restrictive research capability."""
    h = grant.get("history")
    if (
        not h
        or not load_research_settings().history_available
        or not h.get("generation")
        or cfg.frequency == "never"
        or h["binding"] != grant["binding"]
        or h["model_revision"] != grants.get("model_revision")
    ):
        raise Blocked("history_disabled")
    if work:
        now = time.time() if now is None else now
        if next_check(cfg, now, 0, project) != now:
            raise Blocked("paused")
    return h


def current(s, *, expected="", work=False, now=None):
    from ..server import research_access, research_authority

    control = research_authority.account_for(s)
    cfg, _, _, grants = control.preferences()
    project = next((p for p in cfg.projects if (p.workspace_id, p.research_id) == s.scope[2:]), None)
    if not project or not grants.get(scope_key(project), {}).get("history"):
        raise Blocked("history_disabled")
    research_access.available(control)
    other, grant = research_access.validate_project(control, project, grants)
    h = approved(control, cfg, grants, project, grant, work=work, now=now)
    if (expected and h["generation"] != expected) or Path(s.workdir).resolve() != Path(
        other.workdir
    ).resolve():
        raise Blocked("history_changed")
    return h


def check_work(s, h, now):
    """A queued page is not permission to use a previous project's grant."""
    live = current(s, expected=h["generation"], work=True, now=now)
    if any(live.get(k) != h.get(k) for k in ("active_from", "sources", "model_sources", "binding", "inquiry")):
        raise Blocked("history_changed")


def plan_allows(db, store):
    policy = store.policy(db, required=False)
    return not policy or not (
        policy["status"] == "stopped"
        or policy["phase"] in {"user_paused", "user_stopped", "budget_exhausted", "route_closed"}
        or (not policy["plan_revision"] and policy["status"] == "paused")
    )


def reset(db, s, *, generation=None):
    """Purge derived content. Preserve user decisions, provenance digests and actual charges."""
    if schema_version(db) < 30:
        return
    progress = s.one(db, "research_history_progress", "1", required=False)
    if generation and progress and progress["generation"] != generation:
        return
    from .followups import invalidate
    invalidate(db, s, generation=generation)
    db.execute(
        f"""DELETE FROM research_dependencies WHERE {SCOPE_WHERE}
                   AND (consumer_type IN ('history_check','history','history_inquiry')
                   OR source_type IN ('history_source','history','history_inquiry'))""",
        s.scope,
    )
    db.execute(
        f"""DELETE FROM research_continuation_ops WHERE {SCOPE_WHERE}
                   AND kind='change' AND round_key LIKE 'history:%' AND state='rebuild'""",
        s.scope,
    )
    for table in ("research_history_sources", "research_history_progress"):
        db.execute(f"DELETE FROM {table} WHERE {SCOPE_WHERE}", s.scope)
    db.execute(f"DELETE FROM research_history_checks WHERE {SCOPE_WHERE} AND request_id=''", s.scope)
    db.execute(
        f"UPDATE research_history_checks SET refs='[]',coverage='{{}}',state='retired',reason='revoked' "
        f"WHERE {SCOPE_WHERE}",
        s.scope,
    )
    db.execute(
        f"DELETE FROM research_notice_state WHERE {SCOPE_WHERE} AND notice_id IN ("
        f"SELECT notice_id FROM research_notices WHERE {SCOPE_WHERE} AND merge_key LIKE 'history:%')",
        (*s.scope, *s.scope),
    )
    db.execute(f"DELETE FROM research_notices WHERE {SCOPE_WHERE} AND merge_key LIKE 'history:%'", s.scope)
    db.execute(f"DELETE FROM research_discoveries WHERE {SCOPE_WHERE} AND kind='history'", s.scope)
    wake.stage(db, "notice", s.scope)


def clean(control, ws, pid, kind):
    """Never follow a moved workspace. A retry must not erase a newer consent generation."""
    from ..server import research_access
    from .autonomy import ResearchScope

    _, generation, location = kind.split(":", 2)
    store, _ = research_access._bound(
        control, ResearchScope(workspace_id=ws, research_id=pid), expected={"location": location}
    )
    with store.transaction(write=True) as db:
        reset(db, store, generation=generation)
    # Separate transaction. A crash here is harmless as reset is idempotent.
    with control.db(write=True) as db:
        db.execute(
            f"DELETE FROM research_wakeups WHERE {ACCOUNT} AND workspace_id=? AND research_id=? AND kind=?",
            (*control.owner, ws, pid, kind),
        )


def purge_removed(control, before):
    """The outbox locator was committed atomically with loss of the grant."""
    from fastapi import HTTPException

    cfg, _, _, previous = before
    _, _, _, grants = control.preferences()
    for project in cfg.projects:
        key = scope_key(project)
        entry = previous.get(key, {})
        old = entry.get("history")
        if not old or old["generation"] == grants.get(key, {}).get("history", {}).get("generation"):
            continue
        kind = "clear_history:" + old["generation"] + ":" + entry["location"]
        try:
            clean(control, project.workspace_id, project.research_id, kind)
        except (HTTPException, ValueError, LookupError, RuntimeError, OSError, sqlite3.Error):
            logger.warning("历史回顾已停用，工作区暂不可用，保留清理标记")


def model_floor(control, scope, earliest):
    """Only paid/model work waits for both account eligibility and the 24-hour floor."""
    if earliest is None:
        return None
    last = last_attempt(control, scope)
    return max(earliest, last + 86400) if last else earliest


def last_attempt(control, scope, *, db=None):
    if db is None:
        with control.db() as conn:
            return last_attempt(control, scope, db=conn) if conn else 0
    row = db.execute(
        f"SELECT MAX(created) FROM research_usage WHERE {ACCOUNT} "
        "AND workspace_id=? AND research_id=? AND state<>'void' AND material LIKE 'history:%'",
        (*control.owner, *scope),
    ).fetchone()
    return row[0] or 0
