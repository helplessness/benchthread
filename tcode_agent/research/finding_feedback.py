"""Opt-in follow-up for an existing finding review.

Only links and human acknowledgements live on the review. The original user
message and the assistant's turn remain the sole copies of comments and replies.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import closing
from dataclasses import replace

from ..evidence.store import EvidenceStore
from .finding_reviews import ReviewConflict, _SCOPE
from .models import canonical_json, utc_now_iso
from .store import ResearchEventStore

MARKER = ":::tcode-reference 结论退修 · "
STALE = "退修已在其他页面处理或发生变化，请刷新后核对。"
SOURCE_CHANGED = "结论或来源版本已变化，请重新选择原句与材料。"
_NOTE_ID = re.compile(r"^\s*(?:[-*]\s+)?(?:\*\*)?\[(C[1-9]\d?)\](?:\*\*)?\s*(.*)$")
_STATUS = re.compile(r"(修订建议|已修改|需补充)(?:（(?:草案|草稿|建议稿)）|\((?:草案|草稿|建议稿)\))?\s*[：:]\s*(.+)")


def _digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _table_version(reviews, source):
    """Permit only a permutation of complete tabular data rows, not an edited file."""
    if source["kind"] != "evidence" or source.get("content_truncated"):
        return ""
    lines = source["content"].splitlines()
    if len(lines) < 3 or len(lines[0]) > 4000:
        return ""
    # Only simple, single-line records. Never infer a CSV table from prose
    # with commas or attempt to reorder parts of a quoted, multi-line field.
    if '"' in source["content"] or not any(
        len(columns := lines[0].split(delimiter)) >= 2
        and all(c.strip() for c in columns) and len(set(columns)) == len(columns)
        and all(line.count(delimiter) == len(columns) - 1 for line in lines[1:])
        for delimiter in ("\t", ",", "|")
    ):
        return ""
    entry = EvidenceStore.get(source["key"].removeprefix("evidence:"), workdir=reviews.workdir)
    if not entry or entry.source_version != source["version"]:
        raise ReviewConflict(SOURCE_CHANGED)
    # Retain every field of the original source identity (including file hashes).
    table = canonical_json([lines[0], sorted(lines[1:])])
    return replace(entry, content_hash=_digest(table)).source_version


def start_follow_up(reviews, session_id, source, line):
    state = dict(session_id=session_id, revision=1, total=0, done=0, closed=False, confirmations={})
    if line:
        lines = source["content"].splitlines()
        if source.get("content_truncated") or not 1 <= line <= len(lines) or not lines[line-1].strip():
            raise ReviewConflict("该行无法完整定位，请重新选择。")
        selected = lines[line-1]
        if lines.count(selected) != 1:
            raise ReviewConflict("有多行内容相同，请使用带有唯一标识的记录。")
        state.update(row_hash=_digest(selected), table_version=_table_version(reviews, source))
    return state


def _running(state, request_id):
    return bool(request_id and state.get("request_id") == request_id and not state["closed"])


def pending_requests(sessions, settings, active_requests=None):
    """One read-only query per visible research workspace. No transcript or evidence reads."""
    groups = {}
    for s in sessions:
        meta = s.metadata or {}
        project = meta.get("research_id")
        if s.workdir and meta.get("mode") == "research" and project and not meta.get("archive_locked"):
            groups.setdefault((s.tenant_id, s.user_id, s.workspace_id, s.workdir), {})[s.id] = project
    rows = []
    complete = True
    for (tenant, user, workspace, directory), allowed in groups.items():
        try:
            db = ResearchEventStore.read_connection(directory, settings=settings)
            if db is None:
                continue
            with closing(db):
                if not any(c[1] == "follow_up_json" for c in db.execute("PRAGMA table_info(research_finding_reviews)")):
                    continue  # Pre-v35 journals cannot contain follow-ups.
                for row in db.execute(
                    "SELECT r.review_id, r.research_id, r.finding_id, r.finding_revision, r.follow_up_json "
                    "FROM research_finding_reviews r JOIN research_projects p USING "
                    "(tenant_id, user_id, workspace_id, research_id) "
                    "WHERE r.tenant_id=? AND r.user_id=? AND r.workspace_id=? "
                    "AND p.status != 'archived' AND r.follow_up_json != '{}' ORDER BY r.sequence DESC",
                    (tenant, user, workspace),
                ):
                    state = json.loads(row["follow_up_json"])
                    if state["closed"] or allowed.get(state["session_id"]) != row["research_id"]:
                        continue
                    rows.append(dict(workspace_id=workspace, review_id=row["review_id"],
                                     research_id=row["research_id"], finding_id=row["finding_id"],
                                     running=_running(state, (active_requests or {}).get(state["session_id"])),
                                     finding_revision=row["finding_revision"],
                                     **{k: state[k] for k in ("session_id", "total", "done", "revision")}))
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, RuntimeError):
            complete = False
    return {"finding_requests": rows, "finding_requests_complete": complete}


def _read(db, reviews, session_id, review_id):
    row = db.execute(
        "SELECT r.*, f.current_revision, f.statement, p.status AS project_status "
        "FROM research_finding_reviews r JOIN research_findings f USING "
        "(tenant_id,user_id,workspace_id,research_id,finding_id) "
        "JOIN research_projects p USING (tenant_id,user_id,workspace_id,research_id) "
        "WHERE r.tenant_id=? AND r.user_id=? AND r.workspace_id=? AND r.research_id=? AND r.review_id=?",
        (*reviews.scope, review_id),
    ).fetchone()
    state = json.loads(row["follow_up_json"]) if row else {}
    if state.get("session_id") != session_id or not session_id:
        raise LookupError("此会话没有该退修请求。")
    if row["project_status"] == "archived" or not reviews.manager.settings.knowledge_links_active:
        raise ReviewConflict("课题已归档或知识关联未启用。")
    return row, state


def _source(reviews, row, state):
    if row["current_revision"] != row["finding_revision"] or row["statement_excerpt"] not in row["statement"]:
        raise ReviewConflict(SOURCE_CHANGED)
    source = reviews.source(row["source_key"])
    if source["status"] != "active" or not source["content"].strip():
        if source["status"] in {"missing", "stale"} and source.get("notice"):
            raise ReviewConflict(source["notice"])
        raise ReviewConflict("来源已撤回或暂时不可访问，请重新选择。")
    if source["version"] != row["source_version"] and not (
        state.get("table_version") and state["table_version"] == _table_version(reviews, source)
    ):
        raise ReviewConflict(SOURCE_CHANGED)
    if state.get("row_hash"):
        lines = source["content"].splitlines()
        matches = [n for n, text in enumerate(lines) if _digest(text) == state["row_hash"]]
        if len(matches) != 1 or source.get("content_truncated"):
            raise ReviewConflict("原行缺失或无法唯一定位，请重新选择。")
        index = matches[0]
        source["line"] = index + 1
        if state.get("table_version") and index > 0:
            source["header"] = lines[0]
        source["content"] = lines[index]
    return source


def parse_feedback(text):
    """Recognize only a dedicated smart reference, never a speculative model judgement."""
    if MARKER not in text:
        return None
    blocks = [line for line in text.splitlines() if line.startswith(MARKER)]
    if not blocks:
        return None
    try:
        body = text.split("\n" + blocks[0] + "\n", 1)[1] if not text.startswith(blocks[0]) else text.split("\n", 1)[1]
        raw, end, _ = body.partition("\n:::")
        data = json.loads(raw)
        if len(blocks) != 1 or not end or data["schema"] != "finding-feedback.v1":
            raise ValueError
        for key in ("session_id", "research_id", "workspace_id", "review_id", "source_version"):
            if not isinstance(data[key], str) or not 0 < len(data[key]) <= 256:
                raise ValueError
        if type(data["revision"]) is not int or not isinstance(data["comments"], list) or not 1 <= len(data["comments"]) <= 20:
            raise ValueError
        for index, note in enumerate(data["comments"], 1):
            if (note["id"] != f"C{index}" or not isinstance(note["comment"], str)
                    or not 1 <= len(note["comment"].strip()) <= 2000):
                raise ValueError
        return data
    except (IndexError, KeyError, TypeError, ValueError) as exc:
        raise ValueError("请仅附带一组完整的结论退修批注，或移除后重新选择。") from exc


def _tagged_replies(content):
    """Accept explicit labels only. A second line for the same ID is ambiguous."""
    replies = {}
    for line in content.splitlines():
        match = _NOTE_ID.fullmatch(line)
        if not match:
            continue
        key, text = match.groups()
        status = _STATUS.fullmatch(text.strip().replace("**", "", 2))
        if key in replies or not status or not status[2].strip():
            replies[key] = None
        else:
            # Keep the existing wire value and confirmation digest for historical replies.
            kind = "已修改" if status[1] == "修订建议" else status[1]
            replies[key] = {"kind": kind, "text": status[2].strip()[:4000]}
    return replies


def _receipt(session, row, state):
    """Never attach a later turn or a merely similar answer to these comments."""
    from ..session.manager import SessionManager
    if not state.get("message_id"):
        return {}
    messages = SessionManager.visible_messages(session)
    user_index = next((i for i,m in enumerate(messages) if m.id == state["message_id"] and m.role == "user"), None)
    missing = {"notice": "原消息未保存或已撤回，请核对原会话。"}
    if user_index is None:
        return missing
    try:
        data = parse_feedback(messages[user_index].content)
    except ValueError:
        return missing
    if (not data or data["review_id"] != row["review_id"] or data["session_id"] != session.id
            or _digest(canonical_json(data)) != state["feedback_hash"]):
        return missing
    answers = []
    for message in messages[user_index+1:]:
        if message.role == "user":
            break
        if (message.role == "assistant" and message.content and not message.tool_calls
                and message.presentation not in ("async_completion", "async_hidden_prompt")
                and state.get("request_id")
                and (message.metadata or {}).get("native_chat_request_id") == state["request_id"]):
            answers.append(message)
    # Multiple final messages cannot be attributed by position alone.
    answer = answers[0] if len(answers) == 1 else None
    version = _digest(answer.content) if answer else ""
    reply = _tagged_replies(answer.content) if answer else {}
    answer_id = answer.id if answer else ""
    comments = []
    for item in data["comments"]:
        key = item["id"]
        confirmation = state["confirmations"].get(key)
        changed = confirmation and (confirmation["answer_id"] != answer_id
                                    or confirmation.get("answer_version") != version)
        comments.append(dict(id=key, comment=item["comment"], confirmation=confirmation,
                             reply=None if changed else reply.get(key)))
    return dict(message_id=state["message_id"], answer_id=answer_id, answer_version=version, comments=comments)


def detail(reviews, session, review_id, active_request_id=None):
    with closing(reviews._connect()) as db:
        row, state = _read(db, reviews, session.id, review_id)
    result = dict(review_id=review_id, finding_id=row["finding_id"], finding_revision=row["finding_revision"],
                  running=_running(state, active_request_id),
                  statement_excerpt=row["statement_excerpt"], source_version=row["source_version"],
                  reason=row["reason"], **{k: state[k] for k in ("total", "done", "closed", "revision")})
    try:
        result["source"] = _source(reviews, row, state)
    except (ReviewConflict, LookupError) as exc:
        result["notice"] = str(exc)
        return result
    if not result["running"]:
        result.update(_receipt(session, row, state))
    return result


def _update(reviews, session_id, review_id, revision, apply, *, discard=False):
    with closing(reviews._connect()) as db:
        row, state = _read(db, reviews, session_id, review_id)
        if state["closed"] or state["revision"] != revision:
            raise ReviewConflict(STALE)
        source = None if discard else _source(reviews, row, state)
        result = apply(row, state, source)
        with db:
            db.execute("BEGIN IMMEDIATE")
            current, previous = _read(db, reviews, session_id, review_id)
            if previous["revision"] != revision or previous["closed"]:
                raise ReviewConflict(STALE)
            if source is not None:
                if current["current_revision"] != row["finding_revision"]:
                    raise ReviewConflict(SOURCE_CHANGED)
                reviews.require_current_source(db, source)
            state["revision"] += 1
            db.execute(f"UPDATE research_finding_reviews SET follow_up_json=? WHERE {_SCOPE} AND review_id=?",
                       (canonical_json(state), *reviews.scope, review_id))
        return result


def admit(reviews, session, data, message_id, request_id):
    def bind(row, state, source):
        if (state["total"] or not message_id or not request_id
                or data["session_id"] != session.id or data["workspace_id"] != reviews.scope[2]
                or data["research_id"] != reviews.research_id or data["source_version"] != row["source_version"]):
            raise ReviewConflict(STALE)
        state.update(message_id=message_id, request_id=request_id,
                     feedback_hash=_digest(canonical_json(data)), total=len(data["comments"]))
        return {"结论原句": row["statement_excerpt"], "依据": source["content"][:4000],
                **({"表头": source["header"]} if source.get("header") else {}),
                "定位": source["locator"], "行": source.get("line"), "版本": source["version"]}
    return _update(reviews, session.id, data["review_id"], data["revision"], bind)


def decide(reviews, session, review_id, *, revision, action, comment_id="", answer_id="", answer_version="", reason=""):
    def record(row, state, source):
        if action == "withdraw":
            state.update(closed=True, withdrawn_at=utc_now_iso())
            return {"withdrawn": True}
        receipt = _receipt(session, row, state)
        item = next((c for c in receipt.get("comments", []) if c["id"] == comment_id), None)
        if (not item or item["confirmation"] or receipt["answer_id"] != answer_id
                or receipt["answer_version"] != answer_version or action != "confirm"):
            raise ReviewConflict(STALE)
        if (not item["reply"] or item["reply"]["kind"] != "已修改") and not reason.strip():
            raise ValueError("请先补充人工核对依据。")
        state["confirmations"][comment_id] = dict(answer_id=answer_id, answer_version=answer_version,
                                                  reason=reason.strip(), at=utc_now_iso())
        state["done"] = len(state["confirmations"])
        state["closed"] = state["done"] == state["total"]
        return {"done": state["done"], "total": state["total"]}
    return _update(reviews, session.id, review_id, revision, record, discard=action == "withdraw")
