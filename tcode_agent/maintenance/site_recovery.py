"""Offline Web identity verification. No login, bootstrap or service startup here."""
from __future__ import annotations

from contextlib import closing
import sqlite3

from .paths import Blocked, digest
from .snapshot import immutable, _integrity


def audit(root, control, *, stamps=None):
    """Read only a sealed copy, including when receiving a previously prepared move."""
    from ..server.server_discovery import site
    from ..server.site_identity import _seal

    expected = stamps or control.scope
    with immutable(root / ".tcode/auth.sqlite") as db:
        row = db.execute("SELECT * FROM site_identity WHERE singleton=1").fetchone()
        if (not row or _seal(row) != expected.get("site_auth")
                or row["instance"] != control.state["instance_id"] or row["origin"] != site().origin):
            raise Blocked("site_identity_mismatch")
        if not db.execute("SELECT 1 FROM users WHERE id=? AND status='active'", (row["administrator"],)).fetchone():
            raise Blocked("site_administrator_unavailable")
        if db.execute("SELECT MAX(revision) FROM site_decisions").fetchone()[0] != row["revision"]:
            raise Blocked("site_identity_mismatch")
        if db.execute("""SELECT 1 FROM site_removed r JOIN tenant_memberships m
            ON m.tenant_id=r.tenant AND m.user_id=r.user""").fetchone():
            raise Blocked("site_membership_conflict")
        keys = set(map(tuple, db.execute("""SELECT tenant_id, user_id FROM tenant_memberships
            UNION SELECT tenant, user FROM site_removed""")))
        counters = {table: db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0] for table in
                    ("users", "tenants", "tenant_memberships", "site_removed", "site_invites", "site_decisions")}
        for tenant, user in keys:
            if not db.execute("SELECT 1 FROM users u, tenants t WHERE u.id=? AND t.id=?", (user, tenant)).fetchone():
                raise Blocked("site_membership_conflict")
    shares = root / ".tcode/wiki_shares.sqlite3"
    stamp = None
    if shares.exists():
        with immutable(shares) as db:
            value = db.execute("SELECT stamp FROM site_share_stamp WHERE id=1").fetchone()
            stamp = value[0] if value else None
    if expected.get("site_shares") != stamp:
        raise Blocked("site_share_mismatch")
    return keys, counters


def prepare(root, control, reviewer, *, reset_admin=None):
    """Operate only on the just-verified copy. Keep committed decisions and
    resources, invalidate transient logins, and never arm scheduled actions."""
    from ..server.site_identity import record_decision
    from ..server.auth import _hash_password

    members, _ = audit(root, control)
    with closing(sqlite3.connect((root / ".tcode/auth.sqlite").as_uri() + "?mode=rw", uri=True)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN IMMEDIATE")
        action = "relocate"
        subject = control.state["instance_id"]
        if reset_admin is not None:
            account, password = reset_admin
            admin = db.execute("SELECT administrator FROM site_identity WHERE singleton=1").fetchone()[0]
            if admin != account or not 12 <= len(password) <= 1024:
                raise Blocked("site_administrator_required")
            if db.execute("UPDATE users SET password_hash=? WHERE id=? AND status='active'",
                          (_hash_password(password), account)).rowcount != 1:
                raise Blocked("site_administrator_unavailable")
            db.execute("UPDATE site_invites SET status='revoked' WHERE status='open' AND (issuer=? OR email="
                       "(SELECT email FROM users WHERE id=?))", (account, account))
            action, subject = "offline_admin_recovery", account
        db.execute("DELETE FROM auth_sessions")
        db.execute("DELETE FROM site_ephemeral")
        db.execute("DELETE FROM site_codes")
        if db.execute("SELECT 1 FROM sqlite_schema WHERE name='site_clients'").fetchone():
            db.execute("UPDATE site_clients SET token=NULL,revoked=unixepoch() WHERE revoked IS NULL")
        db.execute("UPDATE site_devices SET revoked=unixepoch(),access=NULL,refresh=NULL WHERE revoked IS NULL")
        # Pending grants for execution must be reviewed after moving, including
        # grants whose workspace key and subject are intentionally preserved.
        db.execute("""INSERT OR IGNORE INTO site_authority (tenant,user,generation)
                    SELECT id,'',1 FROM tenants""")
        db.execute("UPDATE site_authority SET generation=generation+1 WHERE user=''")
        stamp = record_decision(db, action, digest(reviewer), subject)
        _integrity(db)
    values = {"site_auth": stamp, "site_shares": control.scope.get("site_shares")}
    if control.scope.get("site_compute"):
        values["site_compute"] = control.scope["site_compute"]
    _, counts = audit(root, control, stamps=values)
    return members, {**values, "site_counts": counts}
