"""Small private indexes for an explicitly opened research view.

Never ingest, migrate, initialize a library, touch embeddings or open original
documents on navigation. Each list covers the latest items only. Full search,
sharing, source verification and editing remain in this site's Web application.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing

from fastapi import HTTPException

from .. import desktop_scope
from ..sqlite_runtime import connect
from . import workdirs
from .site_identity import require


def _open(path):
    for suffix in ("", "-wal", "-shm", "-journal"):
        desktop_scope.checked(path.with_name(path.name + suffix))
    if not path.is_file():
        return None
    db = connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)
    db.execute("PRAGMA query_only=ON")
    db.execute("BEGIN")
    return db


def _titles(db, query, params=()):
    return [str(item[0] or "")[:160] for item in db.execute(query + " LIMIT 12", params)]


def _present(db, name):
    return db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (name,)).fetchone()


def recent(user, ref):
    key = user.tenant_id, user.user_id, ref.workspace_id
    directory = workdirs.verified_site_path(*key)
    owner = desktop_scope.scope(directory)
    require(owner["generation"] == ref.generation, 409)
    base = directory / ".tcode"
    subjects, decisions, evidence, pages = [], [], [], []
    try:
        db = _open(base / "research/research.sqlite3")
        if db is not None:
            with closing(db):
                if _present(db, "research_projects"):
                    subjects = _titles(db, """SELECT title FROM research_projects
                        WHERE tenant_id=? AND user_id=? AND workspace_id=? AND status!='archived'
                        ORDER BY updated_at DESC, research_id""", key)
                if _present(db, "research_experience_items"):
                    decisions = _titles(db, """SELECT title FROM research_experience_items
                        WHERE tenant_id=? AND user_id=? AND workspace_id=? AND superseded_by='' AND state='active'
                        ORDER BY occurred_at DESC, revision DESC""", key)
        db = _open(base / "evidence/evidence.sqlite3")
        if db is not None:
            with closing(db):
                desktop_scope.verify_evidence(db, owner)
                for row in db.execute("""SELECT payload_json FROM evidence_records
                                         ORDER BY created_at DESC, evidence_id LIMIT 12"""):
                    payload = json.loads(row[0])
                    require(payload["metadata"]["desktop_owner"] == owner, 403)
                    evidence.append(str(payload.get("title") or "来源证据")[:160])
        db = _open(base / "plugins/paper_research_workflow/library/wiki/state/wiki.sqlite3")
        if db is not None:
            with closing(db):
                pages = _titles(db, """SELECT title FROM pages WHERE archived_at IS NULL AND status!='archived'
                                       ORDER BY updated_at DESC, page_id""")
        require(desktop_scope.scope(directory) == owner, 409)
        return dict(subjects=subjects, decisions=decisions, evidence=evidence, pages=pages)
    except (sqlite3.Error, OSError, ValueError, KeyError, TypeError) as error:
        raise HTTPException(409, "研究资料暂时无法核对") from error
