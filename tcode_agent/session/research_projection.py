"""Narrow, read-only projection of completed messages.

Never reconstruct a session or ask the FTS/embedding services for candidates.
A manually included message is addressed directly. Its neighbours are not read.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace

from ..message_context import _INTERNAL_USER_PREFIXES, is_real_user_message
from ..sqlite_runtime import connect
from . import preflight
from .store_sqlite import SessionSQLiteStore

_SESSION = """s.tenant_id=? AND s.user_id=? AND s.workspace_id=?
 AND s.parent_id='' AND s.status NOT IN ('archived','deleted','cancelled')
 AND json_valid(s.metadata_json)
 AND NOT coalesce(json_extract(s.metadata_json,'$.archived_at'),0)
 AND NOT coalesce(json_extract(s.metadata_json,'$.archived_by_user'),0)
 AND json_extract(s.metadata_json,'$.side_question') IS NULL
 AND json_extract(s.metadata_json,'$.side_chat') IS NULL
 AND json_extract(s.metadata_json,'$.side_chat_context') IS NULL
 AND json_extract(s.metadata_json,'$.side_chat_imports') IS NULL
 AND json_extract(s.metadata_json,'$.shared_source_id') IS NULL"""
_PROJECT = """json_extract(s.metadata_json,'$.mode')='research'
 AND json_extract(s.metadata_json,'$.research_id')=?"""
_ID = "json_extract(m.message_json,'$.id')"
_JOIN = "messages m JOIN sessions s ON s.id=m.session_id AND s.current_revision=m.session_revision"
_DISPLAY = "session_display_messages m JOIN sessions s ON s.id=m.session_id"
_FINISHED = {"stop", "end_turn", "completed", "complete", "done", "success"}
_BLOCKED = (
    "internal",
    "_internal",
    "summary",
    "tool_calls",
    "tool_call_id",
    "presentation",
    "hidden",
    "_hide_from_frontend",
    "error",
    "draft",
    "side_question",
    "side_chat_source",
    "guidance",
    "turn_interruption",
    "superseded_by_guidance",
    "async_completion_receipt",
    "source_session_id",
    "compaction",
    "research_review",
    "research_grounding",
    "forwarded",
    "side_chat",
    "guidance_handoff",
    "public_commentary",
)
_PREFIXES = (*_INTERNAL_USER_PREFIXES, "[SESSION SUMMARY]", "[COMPACTION", "[SIDE CHAT", "[INTERNAL")


# Predicate before projection: never return an excluded message's body to the caller.
# Keys are application constants. The message itself and all locators are bound values.
@lru_cache(maxsize=1)
def _predicate():
    from ..server.site_history import DERIVED, ENCODED

    keys = ",".join("'" + k + "'" for k in sorted(set(_BLOCKED) | DERIVED | ENCODED | {"wiki_context"}))
    exclusions = " AND ".join(
        "instr(ltrim(json_extract(m.message_json, '$.content')), '" + prefix + "')<>1" for prefix in _PREFIXES
    )
    return f"""json_valid(m.message_json)
        AND json_extract(m.message_json,'$.role') IN ('user','assistant')
        AND json_type(m.message_json,'$.content')='text'
        AND coalesce(json_extract(m.message_json,'$.finish'),'') IN ('','stop','end_turn','completed','complete','success','done')
        AND coalesce(json_extract(m.message_json,'$.metadata.outcome_status'),'') IN ('','completed')
        AND NOT EXISTS(SELECT 1 FROM json_tree(m.message_json) x WHERE
            (x.key IN ({keys}) AND coalesce(x.value,'') NOT IN ('',0,'[]','{{}}'))
            OR (x.key IN ('access','source_access','mode','permission') AND x.value IN ('shared_read_only','wiki_read')))
        AND {exclusions}"""


@contextmanager
def reader(root):
    path = SessionSQLiteStore.db_path(str(root))
    if not path.is_file():
        yield None
        return
    if (
        path.is_symlink()
        or path.parent.is_symlink()
        or path.stat().st_nlink != 1
        or any(Path(str(path) + suffix).is_symlink() for suffix in ("-wal", "-shm", "-journal"))
    ):
        raise PermissionError("无法验证研究会话")
    conn = connect(path.as_uri() + "?mode=ro", isolation_level=None, uri=True, timeout=0.5)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        yield conn
    finally:
        conn.close()


def marker(db, scope):
    """Changes to ordinary conversations cannot re-open a completed research scan."""
    if db is None:
        return None
    return tuple(
        db.execute(
            f"""SELECT count(*),max(s.rowid),sum(s.current_revision),max(s.last_active_at)
            FROM sessions s WHERE {_SESSION} AND {_PROJECT}""",
            scope,
        ).fetchone()
    )


def page(db, scope, after, limit, *, display=False):
    """Return locators only. A frozen maximum makes finite progress under continuous writes."""
    if db is None:
        return [], {}, True
    if display:
        top = after.get("top")
        if top is None:
            top = db.execute(
                f"SELECT coalesce(max(s.rowid),0) FROM sessions s WHERE {_SESSION} AND {_PROJECT}", scope
            ).fetchone()[0]
        rows = db.execute(
            f"""SELECT s.rowid AS position,m.message_order,s.id AS sid,{_ID} AS mid
             FROM {_DISPLAY} WHERE {_SESSION} AND {_PROJECT} AND (s.rowid,m.message_order)>(?,?)
             AND s.rowid<=? ORDER BY s.rowid,m.message_order LIMIT ?""",
            (*scope, after.get("position", 0), after.get("order", -1), top, limit),
        ).fetchall()
    else:
        top = after.get("top")
        if top is None:
            top = db.execute(
                f"SELECT coalesce(max(m.id),0) FROM {_JOIN} WHERE {_SESSION} AND {_PROJECT}", scope
            ).fetchone()[0]
        rows = db.execute(
            f"""SELECT m.id AS position,m.message_order,s.id AS sid,{_ID} AS mid
             FROM {_JOIN} WHERE {_SESSION} AND {_PROJECT} AND m.id>? AND m.id<=?
             ORDER BY m.id LIMIT ?""",
            (*scope, after.get("position", 0), top, limit),
        ).fetchall()
    cursor = (
        {"top": top, "position": rows[-1]["position"], "order": rows[-1]["message_order"]} if rows else {}
    )
    return (
        [{"sid": r["sid"], "mid": r["mid"], "order": r["message_order"], "display": display} for r in rows],
        cursor,
        len(rows) < limit,
    )


def locate(db, scope, locators):
    """Resolve explicit inclusions by key in one bounded query, never by nearby content."""
    if not db or not locators:
        return
    params = [v for loc in locators for v in (loc["sid"], loc["mid"])]
    keys = ",".join(["(?,?)"] * len(locators))
    allowed = f"""FROM {_JOIN} WHERE {_SESSION} AND coalesce(json_extract(s.metadata_json,'$.research_id'),'') IN ('',?)
        AND (m.session_id,{_ID}) IN (VALUES {keys}) GROUP BY m.session_id,{_ID} HAVING count(*)=1"""
    rows = db.execute(f"SELECT m.session_id,{_ID},m.message_order {allowed}", (*scope, *params))
    orders = {(sid, mid): order for sid, mid, order in rows}
    for loc in locators:
        loc["order"] = orders.get((loc["sid"], loc["mid"]), -1)


def visible(item):
    from ..server.site_history import restricted

    if not isinstance(item, dict) or item.get("role") not in ("user", "assistant") or not item.get("id"):
        return False
    if not isinstance(item.get("content"), str) or not item["content"].strip() or restricted(item):
        return False
    meta = item.get("metadata") or {}
    if not isinstance(meta, dict):
        return False
    if any(item.get(key) or meta.get(key) for key in _BLOCKED):
        return False
    if item["content"].lstrip().startswith(_PREFIXES):
        return False
    if meta.get("outcome_status") not in (None, "", "completed") or item.get("finish") not in (
        None,
        "",
        *_FINISHED,
    ):
        return False
    return item["role"] != "user" or is_real_user_message(SimpleNamespace(**item))


def finished(item):
    return bool(
        item.get("finish") in _FINISHED or (item.get("metadata") or {}).get("outcome_status") == "completed"
    )


def _side_or_shared(meta):
    return any(
        meta.get(k) is not None
        for k in ("side_question", "side_chat", "side_chat_context", "side_chat_imports", "shared_source_id")
    )


def _live(scope, sid, mid, revision, root, *, attributed):
    from .manager import SessionManager

    if not preflight.projectable(sid, str(root)):
        return False
    active = SessionManager._sessions.get(sid)
    if active is None:
        return True
    meta = active.metadata or {}
    return (
        (active.tenant_id, active.user_id, active.workspace_id) == scope[:3]
        and not SessionManager.is_archived_session(active)
        and not active.parent_id
        and isinstance(meta, dict)
        and not _side_or_shared(meta)
        and (
            (attributed and meta.get("research_id") in (None, "", scope[3]))
            or (meta.get("mode") == "research" and meta.get("research_id") == scope[3])
        )
        and active.current_revision == revision
    )


def _body(row):
    # Deliberately kept as a single boundary so tests can audit the exact read IDs.
    return json.loads(row["message_json"])


def read(db, scope, locator, root, *, directory=None):
    sid, mid = locator["sid"], locator["mid"]
    if db is None or not sid or not mid:
        return None
    explicit = bool(locator.get("event"))
    criteria = (
        "coalesce(json_extract(s.metadata_json,'$.research_id'),'') IN ('',?)" if explicit else _PROJECT
    )
    join = _DISPLAY if locator.get("display") else _JOIN
    where = f"WHERE {_SESSION} AND {criteria} AND s.id=? AND {_ID}=?"
    args = (*scope, sid, mid)
    if locator.get("order") is not None:
        where += " AND m.message_order=?"
        args = (*args, locator["order"])
    rec = db.execute(
        f"""SELECT s.current_revision,s.workdir,
        json_extract(m.message_json,'$.role') AS author,
        json_extract(m.message_json,'$.finish') AS finish,
        json_extract(m.message_json,'$.metadata.outcome_status') AS outcome
        FROM {join} {where} AND {_predicate()} LIMIT 2""",
        args,
    ).fetchall()
    if len(rec) != 1 or not _live(scope, sid, mid, rec[0][0], root, attributed=explicit):
        return None
    proof = rec[0]
    if directory and (not proof["workdir"] or Path(proof["workdir"]).resolve() != Path(directory).resolve()):
        return None
    if (
        locator.get("display")
        and db.execute(f"SELECT 1 FROM {_JOIN} WHERE m.session_id=? AND {_ID}=?", (sid, mid)).fetchone()
    ):
        return None
    if proof["finish"] not in _FINISHED and proof["outcome"] != "completed":
        if proof["author"] != "user":
            return None
        done = db.execute(
            f"""SELECT 1 FROM {join} WHERE {_SESSION} AND {criteria} AND s.id=?
            AND json_extract(m.message_json,'$.parent_id')=? AND json_extract(m.message_json,'$.role')='assistant'
            AND (json_extract(m.message_json,'$.finish') IN ('stop','end_turn','completed','complete','success','done')
              OR json_extract(m.message_json,'$.metadata.outcome_status')='completed')
            AND {_predicate()} LIMIT 1""",
            (*scope, sid, mid),
        )
        if not done.fetchone():
            return None
    row = db.execute(f"SELECT m.message_json FROM {join} {where}", args).fetchone()
    item = _body(row)
    return (item["role"], item["content"]) if visible(item) else None


def committed(data, revision, root, *, previous=None, messages_changed=True):
    """One hint for the durable, completed exchange, never for partial checkpoints."""
    from ..research import wake

    meta = data.get("metadata") or {}
    if previous:
        next_scope = tuple(data.get(k) for k in ("tenant_id", "user_id", "workspace_id")) + (
            meta.get("research_id") if isinstance(meta, dict) and meta.get("mode") == "research" else "",
        )
        if previous != next_scope:
            wake.emit("chat_invalidated", previous, root=root)
    if not isinstance(meta, dict) or meta.get("mode") != "research" or not meta.get("research_id"):
        return
    scope = tuple(data.get(k) for k in ("tenant_id", "user_id", "workspace_id")) + (meta["research_id"],)
    if not all(scope) or data.get("parent_id") or _side_or_shared(meta):
        return
    if (
        data.get("status") in ("archived", "deleted", "cancelled")
        or meta.get("archived_at")
        or meta.get("archived_by_user")
    ):
        wake.emit("chat_invalidated", scope, root=root)
        return
    messages = data.get("messages") or []
    if not isinstance(messages, (list, tuple)) or not messages or not messages_changed:
        return
    last = messages[-1]
    if isinstance(last, dict) and last.get("role") == "assistant" and visible(last) and finished(last):
        wake.emit("research_chat", scope, f"{data.get('id')}:{last['id']}:{revision}", root=root)
