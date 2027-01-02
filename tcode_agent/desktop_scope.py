"""Admission and observation-only reads for managed desktop and site workspaces."""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from .maintenance.runtime import current
from .sqlite_runtime import connect as sqlite_connect
from .workspace_lifecycle import managed_workspace_lifecycle_for_path


class Unavailable(ValueError):
    pass


def local() -> bool:
    control = current()
    return bool(control and control.scope.get("desktop")) or os.environ.get("TCODE_DESKTOP_SINGLE_USER") == "1"


def managed() -> bool:
    from .server.server_discovery import configured
    return local() or configured()


def require(value, code="workspace_unavailable"):
    if not value:
        raise Unavailable(code)


def identity():
    control = current()
    require(control and control.lease and control.state["admission"] == "normal")
    if local():
        require(control.scope.get("desktop") == "committed")
    else:
        from .server.server_discovery import configured
        require(configured() and control.scope.get("site_auth"))
    return control.root, control.state["instance_id"]


def _subject(instance):
    if local():
        return "local", "local-" + instance
    from .server.site_identity import principal, job_owner
    from .server.site_policy import authority
    task = job_owner.get()
    if task:
        tenant, user, epoch = task
        require(epoch and authority(tenant, user) == epoch, "authorization_expired")
        return tenant, user
    value = principal.get()
    require(value and value.user.tenant_id and value.valid(), "authorization_expired")
    return value.user.tenant_id, value.user.user_id


def decision_epoch():
    """Unlike durable content ownership, a pending operation loses authority on revocation."""
    if local():
        return ""
    from .server.site_policy import authority
    tenant, user = _subject(identity()[1])
    epoch = authority(tenant, user)
    require(epoch, "authorization_expired")
    return epoch


def _marker(base):
    name = "desktop-workspace.json" if local() else "site-workspace.json"
    return checked(Path(base) / ".tcode" / name)


def project_execution(record, previous, target):
    """Only relocate typed execution paths. Preserve file hashes and transcript bytes."""
    result = dict(record)
    for key in ("control_workdir", "worktree_root", "execution_workdir", "workspace_root",
                "inputs_dir", "outputs_dir", "logs_dir", "manifest_path"):
        if not record.get(key):
            continue
        path = Path(record[key])
        for old in previous:
            if path.is_relative_to(old) and ".." not in path.parts:
                result[key] = str(target / path.relative_to(old))
                break
    return result


def execution_record(base, path, owner, *, storage=None, previous=()):
    """Resolve only published managed executions, never a free-form descendant."""
    from .maintenance.paths import read_json
    require(path.parent == base / ".tcode/runs/protein" and path.name not in ("", ".", ".."))
    record = read_json(checked((storage or base) / ".tcode/agent-workspaces" / (path.name + ".json")))
    record = project_execution(record, previous, base)
    require(record.get("desktop_owner") == owner and record.get("isolated") is True
            and record.get("strategy") == "protein_run" and record.get("workspace_id") == path.name
            and record.get("control_workdir") == str(base) and record.get("status") != "cleaned"
            and all(record.get(k) == str(path) for k in ("execution_workdir", "worktree_root", "workspace_root")))
    return record


def check_child(meta, sid, parent, record):
    agent = meta.get("agent_workspace") or {}
    require(parent and parent != sid and record.get("session_id") == sid
            and agent.get("workspace_id") == record["workspace_id"]
            and agent.get("session_id") == sid and agent.get("execution_workdir") == record["execution_workdir"]
            and agent.get("control_workdir") == record["control_workdir"], "session_unavailable")


def verify_marker(base, state):
    """Verify provenance only. A caller must independently authorize its subject."""
    return _verify_marker(base, state, identity()[1])


def _verify_marker(base, state, instance):
    from .maintenance.paths import read_json, Blocked
    owner = {"instance": instance, **{k: state[k] for k in ("tenant_id", "user_id", "workspace_id", "generation")}}
    try:
        require(read_json(_marker(base)) == owner)
    except (Blocked, OSError) as exc:
        raise Unavailable("workspace_unavailable") from exc
    return owner


def scope(workdir):
    root, instance = identity()
    return _workspace_record(workdir, root, _subject(instance), instance)


def _workspace_record(workdir, root, subject, instance):
    """Check a workspace's recorded owner after caller authorization."""
    require(workdir and Path(workdir).is_absolute())
    path = Path(workdir)
    require(path.is_dir() and path == path.resolve())
    state = managed_workspace_lifecycle_for_path(path, server_workdir=root)
    require(state and state["status"] == "active"
            and (state["tenant_id"], state["user_id"]) == subject)
    from .server.workdirs import workspace_storage_root
    base = workspace_storage_root(str(root)) / state["tenant_id"] / state["user_id"] / state["workspace_id"]
    owner = _verify_marker(base, state, instance)
    from .maintenance.paths import Blocked
    try:
        if path != base:
            previous = [Path(old) / base.relative_to(root) for old in current().scope.get("previous_roots", [])]
            execution_record(base, path, owner, previous=previous)
            owner["execution"] = path.name
    except (Blocked, OSError) as exc:
        raise Unavailable("workspace_unavailable") from exc
    return owner


def queued_execution(base, path, *, claims, generation):
    """Read a published Run under the inherited desktop lock, without interactive authority."""
    from .maintenance import runtime
    control = current()
    require(control and control.fd is not None and control.lease is None
            and control.scope.get("desktop") == "committed" and runtime.background_allowed())
    runtime.verify_epoch(control.state["dispatch_epoch"])
    require(os.path.samestat(os.fstat(control.fd), control.lock.lstat()))
    instance = control.state["instance_id"]
    owner = _workspace_record(base, control.root, _subject(instance), instance)
    require("execution" not in owner and generation == owner["generation"]
            and all(claims.get(k) == owner[k] for k in ("tenant_id", "user_id", "workspace_id")))
    require(checked(path).is_dir())
    previous = [Path(old) / base.relative_to(control.root) for old in control.scope.get("previous_roots", [])]
    return execution_record(base, path, owner, previous=previous)


def checked(path):
    path = Path(path)
    require(path.is_absolute() and path.resolve() == path and not path.is_symlink())
    if path.exists() and not path.is_dir():
        require(path.is_file() and path.stat().st_nlink == 1)
    return path


def _read_snapshots(root, subject, sids):
    """One short read transaction. Never acquire workspace locks while it is open."""
    from .server import site_history
    site = not local()
    columns = "workdir,workspace_id,metadata_json,parent_id"
    if site:
        columns += ",display_messages_json,current_revision"
    path = checked(root / ".tcode/sessions.sqlite")
    rows = {}
    try:
        with closing(sqlite_connect(path.as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
            db.execute("BEGIN")
            # A migrated display history may be split into rows while the
            # original JSON projection still exists. Check both if present.
            split_display = site and db.execute(
                "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='session_display_messages'"
            ).fetchone()
            for sid in sids:
                row = db.execute(f"SELECT {columns} FROM sessions WHERE id=? AND tenant_id=? AND user_id=?",
                                 (sid, *subject)).fetchone()
                if not row or not row[0]:
                    continue
                if split_display and any(site_history.restricted({"message_json": msg[0]}) for msg in db.execute(
                        "SELECT message_json FROM session_display_messages WHERE session_id=?", (sid,))):
                    continue
                if site and (site_history.restricted({"display_messages_json": row[4]}) or any(
                        site_history.restricted({"message_json": msg[0]}) for msg in db.execute(
                            "SELECT message_json FROM messages WHERE session_id=? AND session_revision=?",
                            (sid, row[5])))):
                    continue
                rows[sid] = row[:4]
    except (OSError, sqlite3.Error) as exc:
        raise Unavailable("session_unavailable") from exc
    return rows


def _check_record(root, instance, sid, row, owners, *, directory=None, user_id=None, tenant_id=None, workspace_id=None):
    from .server import site_history
    try:
        require(row and (directory is None or Path(directory) == Path(row[0])), "session_unavailable")
        if row[0] not in owners:
            owners[row[0]] = scope(row[0])
        owner = owners[row[0]]
        meta = json.loads(row[2])
        require(isinstance(meta, dict) and owner["workspace_id"] == row[1]
                and (not user_id or owner["user_id"] == user_id)
                and (not tenant_id or owner["tenant_id"] == tenant_id)
                and (not workspace_id or owner["workspace_id"] == workspace_id)
                and meta.get("workspace_generation") == owner["generation"], "session_unavailable")
        if not local():
            require(meta.get("private_site") == instance and not site_history.restricted(meta), "session_unavailable")
        if "execution" in owner:
            child = Path(row[0])
            base = child.parents[3]
            previous = [Path(old) / base.relative_to(root) for old in current().scope.get("previous_roots", [])]
            record = execution_record(base, child, {k: v for k, v in owner.items() if k != "execution"}, previous=previous)
            check_child(meta, sid, row[3], record)
            session_record(row[3], directory=base, workspace_id=owner["workspace_id"])
        return row[0], owner, meta
    except (OSError, sqlite3.Error, json.JSONDecodeError) as exc:
        raise Unavailable("session_unavailable") from exc


def session_record(sid, *, directory=None, user_id=None, tenant_id=None, workspace_id=None):
    """Do not initialize, reconcile or even open the event store for mutation."""
    from .session import preflight
    root, instance = identity()
    require(sid and preflight.visible(sid, str(root)), "session_unavailable")
    row = _read_snapshots(root, _subject(instance), [sid]).get(sid)
    return _check_record(root, instance, sid, row, {}, directory=directory, user_id=user_id,
                         tenant_id=tenant_id, workspace_id=workspace_id)


def session_records(sids, *, tenant_id=None, user_id=None, workspace_id=None):
    """For one read-only page only. Mutations must call session_record afresh."""
    from .session import preflight
    root, instance = identity()
    visible = preflight.visible_ids((sid for sid in dict.fromkeys(sids) if sid), str(root))
    subject = _subject(instance)
    require((not tenant_id or subject[0] == tenant_id) and (not user_id or subject[1] == user_id),
            "authorization_expired")
    owners, result = {}, {}
    for sid, row in _read_snapshots(root, subject, visible).items():
        try:
            result[sid] = _check_record(root, instance, sid, row, owners, tenant_id=tenant_id, user_id=user_id,
                                        workspace_id=workspace_id)
        except Unavailable:
            continue
    return result


def initialize(path, owner, generation):
    """Only during publication of a new, still private workspace."""
    if managed():
        from .maintenance.paths import write_json
        _, instance = identity()
        require((owner.tenant_id, owner.user_id) == _subject(instance))
        marker = _marker(path)
        require(not marker.exists())
        marker.parent.mkdir(mode=0o700, exist_ok=True)
        write_json(marker, dict(instance=instance, tenant_id=owner.tenant_id, user_id=owner.user_id,
                               workspace_id=owner.workspace_id, generation=generation))


def workspace_root(workdir):
    if managed():
        scope(workdir)
    return workdir


def logical_owner(owner):
    """Stable identity for a reference. A controller change invalidates old handles."""
    if not managed():
        return owner
    bound = scope(owner.get("workdir"))
    require(all(owner.get(k) == bound[k] for k in ("tenant_id", "user_id", "workspace_id")))
    return bound


def rebase_session(snapshot):
    """Project an old location only after an approved move. Never patch the log."""
    control = current()
    if not (control and control.scope.get("previous_roots") and snapshot.get("workdir")):
        return snapshot
    directory = Path(snapshot["workdir"])
    for old in control.scope["previous_roots"]:
        if directory.is_relative_to(old):
            target = control.root / directory.relative_to(old)
            meta = dict(snapshot.get("metadata") or {})
            # Startup replays all owners before anyone logs in. Check the event
            # against the relocated root, marker and generation without borrowing
            # the identity of a request that might have triggered lazy loading.
            root, instance = identity()
            if local():
                subject = _subject(instance)
            else:
                require(meta.get("private_site") == instance)
                subject = (snapshot.get("tenant_id"), snapshot.get("user_id"))
            valid = _workspace_record(target, root, subject, instance)
            require(all(snapshot.get(k) == valid[k] for k in ("tenant_id", "user_id", "workspace_id"))
                    and meta.get("workspace_generation") == valid["generation"])
            if meta.get("agent_workspace"):
                meta["agent_workspace"] = project_execution(meta["agent_workspace"], [old], control.root)
            if meta.get("config_snapshot_workdir") == str(directory):
                meta["config_snapshot_workdir"] = str(target)
            return {**snapshot, "workdir": str(target), "metadata": meta}
    return snapshot


def previous_workspace(directory: Path, stored: str) -> Path | None:
    """Accept exactly this workspace's relative location under an approved prior root."""
    control = current()
    if not (control and control.lease and managed() and directory.is_relative_to(control.root)):
        return None
    relative = directory.relative_to(control.root)
    for previous in control.scope.get("previous_roots", []):
        if stored == str(Path(previous) / relative):
            scope(directory)
            return Path(previous)
    return None


def locator(workdir, raw):
    """Resolve a stored attachment field against this workspace only."""
    base, _ = identity()
    directory = Path(workdir)
    scope(directory)
    path = Path(raw)
    if not path.is_absolute():
        path = directory / path
    elif path.is_relative_to("/workspace"):
        path = directory / path.relative_to("/workspace")
    else:
        for old in current().scope.get("previous_roots", []):
            previous = Path(old) / directory.relative_to(base)
            if path.is_relative_to(previous):
                path = directory / path.relative_to(previous)
                break
    require(path.is_relative_to(directory) and ".." not in path.parts, "asset_unavailable")
    return checked(path)


def paper_location(workdir, documents, doc_id):
    """Exactly one registered version. Never fall back to an adjacent legacy file."""
    entries = [d for d in documents if isinstance(d, dict) and d.get("doc_id") == doc_id]
    require(len(entries) == 1 and doc_id and Path(doc_id).name == doc_id and doc_id != "..")
    entry = entries[0]
    library = Path(workdir) / ".tcode/plugins/paper_research_workflow/library"
    folder = library / "docs" / doc_id
    version = entry.get("version_id")
    if version:
        require(isinstance(version, str) and Path(version).name == version and version not in (".", ".."))
        folder /= Path("versions") / version
    expected = folder / "record.json"
    values = [(entry.get("artifacts") or {}).get("record_path"), entry.get("record_path")]
    require(any(values) or version)
    for raw in filter(None, values):
        path = Path(raw)
        if not path.is_absolute() and path.parts[:1] == ("docs",):
            path = library / path
        require(locator(workdir, path) == expected)
    return checked(expected)


def paper_payload(workdir, payload):
    """Only relocate typed file locators. Free text and stored hashes never change."""
    if isinstance(payload, list):
        return [paper_payload(workdir, item) for item in payload]
    if not isinstance(payload, dict):
        return payload
    result = {}
    for key, value in payload.items():
        if (key.endswith("_path") and isinstance(value, str) and value
                and Path(value).is_absolute() and key != "source_path"):
            result[key] = str(locator(workdir, value))
        else:
            result[key] = paper_payload(workdir, value)
    return result


def verify_evidence(db, owner, *, initialize=False, audit=False):
    """Verify on every connection, even on a path whose search index is cached."""
    from .maintenance.paths import digest
    key = digest(owner)
    # Only a blank database can be enrolled. Never adopt an unowned index.
    if initialize and not db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
            db.execute("CREATE TABLE evidence_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL)")
            db.execute("INSERT INTO evidence_meta VALUES('desktop_owner',?)", (key,))
        db.commit()
    require(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='evidence_meta'").fetchone()
            and db.execute("SELECT 1 FROM evidence_meta WHERE key='desktop_owner' AND value=?",
                           (key,)).fetchone(), "evidence_owner_mismatch")
    if audit:
        for row in db.execute("SELECT payload_json FROM evidence_records UNION ALL SELECT previous_json FROM evidence_history"):
            payload = json.loads(row[0])
            require(payload.get("metadata", {}).get("desktop_owner") == owner, "evidence_owner_mismatch")
