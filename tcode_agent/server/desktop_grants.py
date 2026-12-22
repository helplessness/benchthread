"""Keep the latest confirmed directory decisions outside restorable business data.

The guarded record is published before the workspace transaction becomes
visible. A failed or restored workspace transaction is reconciled under the
same lock before serving. The only replayable object is the grant set for
the exact installation, principal and workspace generation.
"""
from __future__ import annotations

import os
import stat
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException

from ..maintenance import runtime as maintenance
from ..maintenance.paths import Blocked, digest

_KEY = "tenant=? AND user=? AND workspace=? AND generation=?"


def _owner(runtime):
    control = maintenance.current()
    if not control or not control.scope.get("desktop"):
        if os.environ.get("TCODE_DESKTOP_SINGLE_USER") == "1":
            raise Blocked("desktop_owner_required")
        return None
    if control.root != Path(runtime).resolve() or control.scope["desktop"] != "committed":
        raise Blocked("desktop_identity_mismatch")
    return control


def _snapshot(db, key):
    row = db.execute(f"SELECT revision,default_id FROM desktop_root_sets WHERE {_KEY}", key).fetchone()
    if not row:
        return None
    roots = db.execute(f"SELECT * FROM desktop_roots WHERE {_KEY} ORDER BY root_id", key)
    return {"key": list(key), **dict(row), "roots": [dict(r) for r in roots]}


def _check_scope(control, key):
    if list(key[:2]) != ["local", "local-" + control.state["instance_id"]]:
        raise Blocked("desktop_grant_owner_mismatch")


def verify_mirror(runtime, db, key):
    """Fail closed between a durable decision and a lost workspace commit."""
    control = _owner(runtime)
    if not control:
        return
    _check_scope(control, key)
    record = control.scope.get("desktop_grants", {}).get(digest(key))
    expected = {k: v for k, v in record.items() if k != "operation"} if record else None
    if (_snapshot(db, key) != expected or (not record and db.execute(
            f"SELECT 1 FROM desktop_roots WHERE {_KEY} LIMIT 1", key).fetchone())):
        raise HTTPException(409, "目录授权尚未恢复，请重启本机工作区后重试")


def preserve(runtime, db, key, previous):
    control = _owner(runtime)
    if not control:
        return
    _check_scope(control, key)
    decision = _snapshot(db, key)
    if not decision or previous == decision["revision"]:
        return
    if control.scope.get("owner_pid") != os.getpid() or not control.lease:
        raise Blocked("desktop_grant_owner_required")
    records = dict(control.scope.get("desktop_grants", {}))
    scope = digest(key)
    prior = records.get(scope, {})
    if previous != prior.get("revision"):
        raise Blocked("desktop_grant_revision_mismatch")
    operation = uuid4().hex
    db.execute("""CREATE TABLE IF NOT EXISTS desktop_grant_actions (
        operation TEXT PRIMARY KEY, scope TEXT NOT NULL, revision INTEGER NOT NULL,
        digest TEXT NOT NULL, UNIQUE(scope,revision))""")
    db.execute("INSERT INTO desktop_grant_actions VALUES (?,?,?,?)",
               (operation, scope, decision["revision"], digest(decision)))
    records[scope] = {**decision, "operation": operation}
    control.change(scope={"desktop_grants": records},
                   action=(scope, operation, "grant", "confirmed", digest(decision)))


def reconcile(control):
    """Called once, while the application is still offline. Never follow restored grants."""
    from . import project_roots

    records = control.scope.get("desktop_grants", {})
    with project_roots.database(str(control.root)) as db:
        db.execute("BEGIN IMMEDIATE")
        for row in db.execute("SELECT tenant,user,workspace,generation FROM desktop_root_sets").fetchall():
            key = tuple(row)
            if digest(key) not in records:
                db.execute(f"DELETE FROM desktop_roots WHERE {_KEY}", key)
                db.execute(f"DELETE FROM desktop_root_sets WHERE {_KEY}", key)
        for scope, record in records.items():
            key = record["key"]
            _check_scope(control, key)
            state = db.execute("""SELECT generation,status FROM workspace_states WHERE
                tenant_id=? AND user_id=? AND workspace_id=?""", key[:3]).fetchone()
            if not state or state["generation"] != key[3] or state["status"] != "active":
                continue
            value = {k: v for k, v in record.items() if k != "operation"}
            if digest(key) != scope:
                raise Blocked("desktop_grant_scope_mismatch")
            if _snapshot(db, key) == value:
                continue
            db.execute(f"DELETE FROM desktop_roots WHERE {_KEY}", key)
            db.execute("INSERT OR REPLACE INTO desktop_root_sets VALUES (?,?,?,?,?,?)",
                       (*key, value["revision"], value["default_id"]))
            for item in value["roots"]:
                # Preserve the original physical identity. A path alone cannot
                # rebind an offline or replaced directory.
                db.execute("INSERT INTO desktop_roots VALUES (?,?,?,?,?,?,?,?,?,?)",
                           (*key, *(item[k] for k in ("root_id", "path", "device", "inode", "access", "grant_id"))))


def check(row):
    if not row.get("grant_id"):
        return
    control = maintenance.current()
    if control and control.scope.get("desktop"):
        key = [row[k] for k in ("tenant", "user", "workspace", "generation")]
        saved = control.scope.get("desktop_grants", {}).get(digest(key), {})
        if row not in saved.get("roots", ()):
            raise HTTPException(409, "目录授权已变更，请重新选择")
    elif os.environ.get("TCODE_DESKTOP_SINGLE_USER") == "1":
        raise HTTPException(403, "本机目录授权不可用")
    try:
        current = Path(row["path"]).lstat()
        if not stat.S_ISDIR(current.st_mode) or (current.st_dev, current.st_ino) != (row["device"], row["inode"]):
            raise HTTPException(409, "目录已变化，待重新关联")
    except OSError as exc:
        raise HTTPException(409, "目录不可用，待重新关联") from exc
