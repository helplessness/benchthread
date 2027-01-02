"""A durable, per-account compute reservation, independent of model token limits."""

from __future__ import annotations

from ..server.research_authority import account_for
from ..server.research_counter import free_limits
from .autonomy import ACCOUNT
from .decision_store import Conflict, digest
from .models import canonical_json

# One in-flight operation per account across workspaces. No paid instruments.
TABLE = "research_compute_usage"


def _schema(db):
    db.execute(f"""CREATE TABLE IF NOT EXISTS {TABLE} (
        tenant_id TEXT NOT NULL,user_id TEXT NOT NULL,reservation TEXT NOT NULL,
        scope TEXT NOT NULL,binding TEXT NOT NULL,state TEXT NOT NULL,maximum TEXT NOT NULL,
        actual TEXT NOT NULL DEFAULT '{{}}',created REAL NOT NULL,updated REAL NOT NULL,
        PRIMARY KEY(tenant_id,user_id,reservation))""")
    db.execute(f"""CREATE UNIQUE INDEX IF NOT EXISTS research_compute_active ON {TABLE}
        (tenant_id,user_id) WHERE state IN ('held','unknown')""")


def reserve(work, now):
    limits = work.spec["target"]["limits"]
    if not free_limits(limits):
        raise Conflict("不支持费用未知或可能收费的工具")
    account = account_for(work.s)
    with account.db(write=True) as db:
        _schema(db)
        record = db.execute(
            f"SELECT * FROM {TABLE} WHERE {ACCOUNT} AND reservation=?",
            (*account.owner, work.key),
        ).fetchone()
        if record:
            if (
                record["binding"] != work.binding
                or record["scope"] != digest(work.s.scope)
                or record["state"] != "held"
                or record["maximum"] != canonical_json(limits)
            ):
                raise Conflict("原计算预留不再有效")
            return True
        if db.execute(
            f"SELECT 1 FROM {TABLE} WHERE {ACCOUNT} AND state IN ('held','unknown')",
            account.owner,
        ).fetchone():
            return False
        db.execute(
            f"""INSERT INTO {TABLE} (tenant_id,user_id,reservation,scope,binding,state,maximum,created,updated)
            VALUES(?,?,?,?,?,'held',?,?,?)""",
            (
                *account.owner,
                work.key,
                digest(work.s.scope),
                work.binding,
                canonical_json(limits),
                now,
                now,
            ),
        )
    return True


def change(work, state, actual, now):
    account = account_for(work.s)
    values = canonical_json(actual)
    with account.db(write=True) as db:
        _schema(db)
        current = db.execute(
            f"SELECT * FROM {TABLE} WHERE {ACCOUNT} AND reservation=? AND scope=? AND binding=?",
            (*account.owner, work.key, digest(work.s.scope), work.binding),
        ).fetchone()
        if not current:
            if state == "void":
                return
            raise Conflict("没有相符的计算预留")
        if current["state"] in ("settled", "void"):
            if current["state"] == state and current["actual"] == values:
                return
            raise Conflict("计算已结清")
        db.execute(
            f"UPDATE {TABLE} SET state=?,actual=?,updated=? WHERE {ACCOUNT} AND reservation=?",
            (state, values, now, *account.owner, work.key),
        )
