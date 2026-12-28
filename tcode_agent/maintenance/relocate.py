"""Approved same-host moves of an offline, self-contained desktop or Web installation."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path

from .guard import Control
from .inventory import inventory
from .paths import Blocked, digest, exclusive, overlaps, require_root, reservation, sync_dir, targets
from .snapshot import _copy, _files, _integrity, _sync_copy, capture, immutable, verified, with_templates


@contextmanager
def _destination_environment(old, new):
    # This runs only in the local maintenance process, never inside an app.
    keys = {"TCODE_WORKDIR": str(new)}
    for key, path in targets(old).items():
        if key in ("workdir", "control", "derived_trackers"):
            continue
        if not path.is_relative_to(old):
            if key not in ("CONFIG_ROOT", "TCODE_ENV_FILE", "TCODE_MCP_CONFIG"):
                raise Blocked("move_external_storage")
            continue
        env = key if key.startswith("TCODE_") else "TCODE_" + key
        keys[env] = str(new / path.relative_to(old))
    before = os.environ.copy()
    try:
        os.environ.update(keys)
        yield
    finally:
        for key in keys:
            if key in before:
                os.environ[key] = before[key]
            else:
                os.environ.pop(key, None)


def history_start(owner: Control) -> int:
    """The readable interval survives consecutive verified moves, never a recovery freeze."""
    cycle = owner.state["cycle"]
    receipt = owner.scope.get("receipt", {})
    if (owner.scope.get("site_move") == "committed" and owner.state["admission"] == "normal"
            and owner.state["snapshot_ref"] == digest(receipt)):
        first = receipt.get("settled_since")
        if type(first) is int and 0 <= first < cycle:
            return first
    return cycle


def _settled_links(root, counts):
    """The station ledger, not the queued submission event, owns the job state."""
    if not counts.get("accepted_jobs"):
        return {}
    from ..server.compute.storage import JOIN, STATION, UNSETTLED

    links = {}
    with immutable(root / STATION) as db:
        if (counts.get("held_jobs") or counts.get("handoff_gaps") or db.execute(
                "SELECT 1 FROM station_request r LEFT JOIN dispatch_attempt d USING(execution_id)"
                f" WHERE {UNSETTLED} LIMIT 1").fetchone()):
            raise Blocked("move_task_review_required")
        for row in db.execute(JOIN):
            spec = json.loads(row["approved_spec_ref"])
            link = spec.get("session")
            if link:
                links[row["execution_id"]] = (
                    link["session_id"], row["tenant_id"], row["user_id"], link["workspace_id"],
                    link["generation"], row["attempt"], row["instance_id"], spec["request"]["origin_ref"])
    return links


def _check_task_history(db, scope, original, sessions, settled):
    """Allow only inert tool history and proven station receipts. Never edit task/event payloads."""
    from ..runtime.task_runtime import task_runtime_id_for_external_job, task_runtime_id_for_tool_call

    for sid, raw in db.execute("SELECT session_id,payload FROM task_runtime_records WHERE scope_id=?", (scope,)):
        record = json.loads(raw)
        session = sessions.get(sid)
        if not session or original != session[3] or record.get("tracker_task_id"):
            raise Blocked("move_task_review_required")
        tenant, user, workspace, _, generation = session
        meta = record.get("metadata") or {}
        if any(meta.get(k) not in (None, "", v) for k, v in (
                ("tenant_id", tenant), ("user_id", user), ("workspace_id", workspace),
                ("workspace_generation", generation))):
            raise Blocked("move_task_review_required")
        key = record.get("external_id")
        if record["runtime_kind"] == "mcp_job" and record.get("source") == "site":
            expected = (sid, tenant, user, workspace, generation, meta.get("attempt"),
                        meta.get("instance_id"), meta.get("origin_ref"))
            if (key and meta.get("site_execution") == key and settled.get(key) == expected
                    and record["runtime_id"] == task_runtime_id_for_external_job(key)
                    and (meta.get("tenant_id"), meta.get("user_id"), meta.get("workspace_id"),
                         meta.get("workspace_generation")) == expected[1:5]):
                continue
        if (key and record["runtime_kind"] == "agent_tool"
                and record["runtime_id"] == task_runtime_id_for_tool_call(sid, key)):
            result = meta.get("result_metadata") or {}
            if result.get("accepted_async") is True:
                link = settled.get(result.get("execution_id"))
                if (record.get("source") == "mcp" and link and
                        link[:5] == (sid, tenant, user, workspace, generation)):
                    continue
            elif record["status"] in {"completed", "failed", "cancelled"}:
                continue
        raise Blocked("move_task_review_required")


def _remap(copy, owner, target, manifest, *, members=None):
    """Change query projections only. The event log and saved file bytes stay intact."""
    old, new = owner.root, target.root
    settled = _settled_links(copy / "data", manifest["inventory"]["counts"]) if members is not None else {}
    owners = {}
    ontology = copy / "data/.tcode/ontology/public-system"
    if ontology.exists():
        from ..ontology_core.system_admin import active
        try:
            active(ontology)
        except (KeyError, TypeError, ValueError, OSError) as exc:
            raise Blocked("move_damaged_ontology") from exc
    workspaces = {}
    db_path = copy / "data/.tcode/workspaces.sqlite3"
    if members is None or db_path.is_file():
        with immutable(db_path) as db:
            if db.execute("SELECT 1 FROM sqlite_schema WHERE name='workspace_states'").fetchone():
                for row in db.execute("SELECT tenant_id,user_id,workspace_id,status,generation FROM workspace_states"):
                    if (tuple(row[:2]) not in members if members is not None else
                            tuple(row[:2]) != ("local", "local-" + owner.state["instance_id"])):
                        raise Blocked("move_owner_mismatch")
                    rel = Path("workdirs", *row[:3])
                    if (any(Path(k).name != k or k in ("", ".", "..") for k in row[:3])
                            or (row[3] == "active" and not (copy / "data" / rel).is_dir())):
                        raise Blocked("move_workspace_missing")
                    if row[3] == "active":
                        from .paths import read_json
                        marker = read_json(copy / "data" / rel / ".tcode" /
                                           ("site-workspace.json" if members is not None else "desktop-workspace.json"))
                        if marker != {
                                "tenant_id": row[0], "user_id": row[1], "workspace_id": row[2],
                                "generation": row[4], "instance": owner.state["instance_id"]}:
                            raise Blocked("move_workspace_mismatch")
                        evidence = copy / "data" / rel / ".tcode/evidence/evidence.sqlite3"
                        if evidence.exists():
                            from ..desktop_scope import verify_evidence
                            try:
                                with immutable(evidence) as db_evidence:
                                    verify_evidence(db_evidence, marker, audit=True)
                            except (ValueError, TypeError, AttributeError, sqlite3.Error) as exc:
                                raise Blocked("move_evidence_mismatch") from exc
                    workspaces[tuple(row[:3])] = (rel, row[4])

    sessions = copy / "data/.tcode/sessions.sqlite"
    if sessions.is_file():
        with closing(sqlite3.connect(sessions.as_uri() + "?mode=rw", uri=True)) as db, db:
            db.execute("PRAGMA trusted_schema=OFF")
            from .. import desktop_scope
            rows = db.execute(
                "SELECT id,tenant_id,user_id,workspace_id,workdir,metadata_json,parent_id FROM sessions"
            ).fetchall()
            parents = {row[0]: row[1:5] for row in rows}
            for sid, tenant, user, workspace, original, raw, parent in rows:
                meta = json.loads(raw)
                pair = workspaces.get((tenant, user, workspace))
                if not pair or meta.get("workspace_generation") != pair[1]:
                    raise Blocked("move_session_mismatch")
                base = old / pair[0]
                if original != str(base):
                    if parents.get(parent) != (tenant, user, workspace, str(base)):
                        raise Blocked("move_session_mismatch")
                    try:
                        record = desktop_scope.execution_record(
                            base, Path(original), dict(tenant_id=tenant, user_id=user, workspace_id=workspace,
                                                       generation=pair[1], instance=owner.state["instance_id"]),
                            storage=copy / "data" / pair[0],
                            previous=[Path(p) / pair[0] for p in owner.scope.get("previous_roots", [])])
                        desktop_scope.check_child(meta, sid, parent, record)
                    except (Blocked, TypeError, ValueError) as exc:
                        raise Blocked("move_session_mismatch") from exc
                    if not (copy / "data" / Path(original).relative_to(old)).is_dir():
                        raise Blocked("move_session_mismatch")
                relocated = str(new / Path(original).relative_to(old))
                owners[sid] = (tenant, user, workspace, original, pair[1])
                if meta.get("config_snapshot_workdir") == original:
                    meta["config_snapshot_workdir"] = relocated
                if meta.get("agent_workspace"):
                    meta["agent_workspace"] = desktop_scope.project_execution(meta["agent_workspace"], [old], new)
                if db.execute("UPDATE sessions SET workdir=?, metadata_json=? WHERE id=? AND workdir=?",
                              (relocated, json.dumps(meta), sid, original)).rowcount != 1:
                    raise Blocked("move_session_mismatch")
            _integrity(db)
    partitions = manifest["inventory"]["partitions"]
    for key, record in partitions.items():
        relative = Path(key).relative_to("data")
        if record["original"] != str(old / relative):
            raise Blocked("move_partition_mismatch")
        db_path = copy / record["database"]
        with closing(sqlite3.connect(db_path.as_uri() + "?mode=rw", uri=True)) as db, db:
            db.execute("PRAGMA trusted_schema=OFF")
            # In-flight work or path-bearing trackers need a separate T3 review.
            _check_task_history(db, record["scope"], record["original"], owners, settled)
            if db.execute("UPDATE task_runtime_imports SET workdir=? WHERE scope_id=? AND workdir=?",
                          (str(new / relative), record["scope"], record["original"])).rowcount != 1:
                raise Blocked("move_partition_mismatch")
            _integrity(db)
    if manifest["inventory"]["counts"].get("tracker_tasks"):
        raise Blocked("move_task_review_required")
    sources = {k: Path(v) for k, v in manifest["sources"].items()}
    sources["data"] = new
    decisions = frozenset((a["kind"], a["fact_ref"]) for a in owner.actions() if a["phase"] == "confirmed")
    result = inventory(copy, sources, _files(copy), decisions=decisions, control=owner)
    if (result["issues"] or result["counts"] != manifest["inventory"]["counts"]
            or result["services"] != manifest["inventory"]["services"]):
        raise Blocked("move_inventory_mismatch")
    return {k: result[k] for k in ("partitions", "owners", "services")}


def _handoff(source, target, receipt):
    """Both locks are held. Closing the old admission always precedes opening the new."""
    from ..server.desktop_identity import _record, _verify

    if target.scope.get("receipt") != receipt or digest(_files(target.root)) != receipt["files"]:
        raise Blocked("move_receipt_mismatch")
    kind = "site_move" if source.scope.get("site_auth") else "desktop"
    if kind == "site_move":
        from .site_recovery import audit
        _, counts = audit(target.root, target)
        if counts != target.scope["site_counts"]:
            raise Blocked("site_receipt_mismatch")
    else:
        for name in ("auth.sqlite", "workspaces.sqlite3"):
            _verify(target.root / ".tcode" / name, _record(target))
    proposed = target._verify_paths()
    if proposed["locations"] != receipt["locations"]:
        raise Blocked("configuration_changed")
    with exclusive(source.registry, directory=True, existing=True):
        # Release only the shared configuration reservation. The old path
        # itself stays reserved permanently, including after a backup restore.
        if source.scope.get(kind) != "retired":
            source.change(mode="OFF", admission="closed",
                          scope={kind: "retired", "retired_to": target.key, "receipt": receipt})
        if source.scope.get("retired_to") != target.key or source.scope.get("receipt") != receipt:
            raise Blocked("move_receipt_mismatch")
        old = reservation({"workdir": source.root})
        old["locations"] = source.claim["targets"]["locations"]
        source._publish(old, source.claim["object"])
        target._load_approval(proposed, inspect_only=True)
        target.read()
        target._publish(proposed, target.claim["object"], moved_site=kind == "site_move")
        target.change(mode="R4", admission="normal", snapshot_ref=digest(receipt),
                      boundary_ref=digest(receipt), scope={kind: "committed"})


def _embedded_service_id(sealed: Path) -> str:
    # Only reconstruct the self-host default. The caller must still match
    # the sealed instance, service registration and every file owner.
    if "TCODE_SITE_FILES" in os.environ:
        return os.environ["TCODE_SITE_FILES"]
    if not (sealed / "data/.tcode/site-tls/ca.pem").is_file():
        return ""
    from ..server.self_host import default_file_service_id
    from ..server.server_discovery import site

    cfg = site()
    return default_file_service_id(cfg.origin) if cfg.mode == "lab" and not cfg.proxy else ""


def _embedded_files_only(sealed, report, source):
    """A Web move may carry only its registered SDK service and exact owner set."""
    base = Path("data/.tcode/site-files")
    root = sealed / base
    service_id = _embedded_service_id(sealed)
    if not service_id or not (root / "service/artifacts.sqlite3").is_file():
        return False
    with immutable(sealed / "data/.tcode/auth.sqlite") as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='site_file_identity'").fetchone():
            return False
        if not db.execute("SELECT 1 FROM site_file_identity WHERE service=? AND instance=?",
                          (service_id, source.state["instance_id"])).fetchone():
            return False
        people = set(map(tuple, db.execute("""SELECT tenant_id, user_id FROM tenant_memberships
                                           UNION SELECT tenant, user FROM site_removed""")))
    expected = {(base / "service").as_posix(): service_id}
    with immutable(root / "service/artifacts.sqlite3") as db:
        for owner, context in db.execute("SELECT id,context FROM file_owners"):
            if tuple(json.loads(context)) not in people:
                return False
            expected[(base / "owners" / owner).as_posix()] = service_id
    return expected == report["services"]


def move(source: Control, destination: Path, reviewer: str, *, web=False, reset_admin=None) -> dict:
    from ..server.desktop_identity import verify

    kind = "site_move" if web else "desktop"
    if web != bool(source.scope.get("site_auth")) or (not web and reset_admin):
        raise Blocked("wrong_runtime_type")
    if web:
        from ..server.server_discovery import configured
        if (not configured() or os.getenv("TCODE_WIKI_SHARES_DB")
                or os.getenv("TCODE_WORKSPACE_STATE_DB")
                or targets(source.root).get("USER_WORKDIRS_ROOT", source.root / "workdirs") != source.root / "workdirs"):
            raise Blocked("move_unverified_site_storage")

    if not reviewer.strip() or not destination.is_absolute() or destination.is_symlink():
        raise Blocked("move_approval_required")
    target = Control(require_root(destination))
    if (not source.lease or not target.root.parent.is_dir()
            or overlaps(reservation({"workdir": target.root}), reservation({"workdir": source.root}))):
        raise Blocked("move_invalid_target")
    retired = source.scope.get(kind) == "retired"
    if retired:
        if (source.scope.get("retired_to") != target.key or not target.approval.exists()
                or source.scope["receipt"]["approval"] != digest(reviewer)):
            raise Blocked("move_receipt_mismatch")
        token = source.scope["receipt"]["snapshot"]
    else:
        source.require_normal()
        if not web:
            verify(source)
        if target.root.exists() or target.approval.exists():
            raise Blocked("move_unused_destination_required")
        if not web and source.scope.get("profile") != "full":
            raise Blocked("move_recovery_in_progress")
        token = capture(source, freeze=False, extra=with_templates(source.root))
    sealed, manifest = verified(source, token)
    report = manifest["inventory"]
    if report["issues"] or (report["services"] and not (web and _embedded_files_only(sealed, report, source))):
        raise Blocked("move_unverified_storage")
    with _destination_environment(source.root, target.root):
        with target.hold(create=True, desktop=not web, _receive=source):
            if (target.scope.get(kind) != "receiving" or target.scope.get("source") != source.key
                    or target.state["instance_id"] != source.state["instance_id"]):
                raise Blocked("move_target_unavailable")
            if retired:
                receipt = source.scope["receipt"]
            else:
                if any(target.root.iterdir()):
                    raise Blocked("move_unused_destination_required")
                with tempfile.TemporaryDirectory(dir=target.directory) as tmp:
                    stage = Path(tmp) / "copy"
                    _copy(sealed, stage, manifest["files"])
                    data = stage / "data"
                    members, web_scope = None, {}
                    if web:
                        from .site_recovery import prepare
                        members, web_scope = prepare(data, source, reviewer, reset_admin=reset_admin)
                    checked = _remap(stage, source, target, manifest, members=members)
                    contents = _files(data)
                    shutil.copytree(data, target.root, copy_function=_sync_copy,
                                    dirs_exist_ok=True, symlinks=True)
                    sync_dir(target.root)
                if _files(source.root) != _files(sealed.parent / "raw/data"):
                    raise Blocked("source_changed")
                receipt = {"snapshot": token, "approval": digest(reviewer), "files": digest(contents),
                           "locations": target._verify_paths()["locations"]}
                if web and report["counts"].get("accepted_jobs"):
                    receipt["settled_since"] = history_start(source)
                target.change(cycle=source.state["cycle"] + 1,
                              dispatch_epoch=source.state["dispatch_epoch"] + 1,
                              scope={**web_scope, "receipt": receipt, "sessions": source.scope.get("sessions", {}),
                                     "previous_roots": [*source.scope.get("previous_roots", []), str(source.root)],
                                     "desktop_grants": source.scope.get("desktop_grants", {}),
                                      "inventory": checked,
                                      "installed_templates": source.scope.get("installed_templates"),
                                      "sources": {**manifest["sources"], "data": str(target.root)}})
            _handoff(source, target, receipt)
            return {**target.status(), "snapshot": token, "counts": manifest["inventory"]["counts"]}
