"""Logical checks on an offline copy. Never use initializing service getters."""

from __future__ import annotations

import json
import os
import re
from collections import Counter, defaultdict
from pathlib import Path

from .paths import Blocked, digest, read_json
from .snapshot import _files, immutable


def _records(folder, field, issues):
    rows = {}
    if not folder.exists():
        return rows
    for path in sorted(folder.iterdir()):
        if path.name.endswith(".lock"):
            continue
        if path.suffix != ".json":
            issues.add("pending_file")
            continue
        try:
            row = read_json(path)
        except Blocked:
            issues.add("invalid_record")
            continue
        if row.get(field) != path.stem or not row.get("status") or path.stem in rows:
            issues.add("wrong_record_identity")
            continue
        rows[path.stem] = row
    return rows


def workflows(root: Path, published: dict | None = None, *, source: str = "data",
              decisions: frozenset = frozenset()) -> tuple[dict, set]:
    """Audit both directions, including an older pointer left by an interrupted retry."""
    issues = set()
    base = root / ".tcode/workflow"
    drafts = _records(base / "drafts", "draft_id", issues)
    runs = _records(base / "runs", "run_id", issues)
    swarms = _records(root / ".tcode/runtime/swarm_runs", "run_id", issues)
    links = defaultdict(list)
    operations = set()
    local_templates = {}
    for path in (base / "templates").glob("*"):
        try:
            row = read_json(path)
            op = row["operations"][digest([row["source_draft_id"], row["operation_id"]])]
            if (not row["owner"] or row["key"].casefold() != path.stem
                    or row["digest"] != digest(row["template"]) or op["digest"] != row["digest"]
                    or op["version"] != row["version"] or bool(row["deleted"]) != (row["template"] is None)):
                issues.add("unverified_private_template")
            for ref, proof in row["operations"].items():
                operation = proof["operation_id"]
                if ref != digest([proof["source_draft_id"], operation]):
                    issues.add("unverified_private_template")
                if proof.get("source_draft_id"):
                    key = (proof["source_draft_id"], operation)
                    local_templates[key] = proof
                    if drafts.get(key[0], {}).get("desktop_scope") != row["owner"]:
                        issues.add("template_owner_mismatch")
        except (Blocked, KeyError, TypeError, AttributeError):
            issues.add("unverified_private_template")
    for key, run in runs.items():
        meta = run.get("metadata") or {}
        draft_id = meta.get("workflow_draft_id")
        if not draft_id:
            if meta.get("created_from") == "temporary_workflow_draft":
                issues.add("draft_reference_missing")
            continue
        links[draft_id].append(key)
        draft = drafts.get(draft_id)
        if not draft:
            issues.add("draft_missing")
            continue
        if meta.get("user_id") != draft.get("owner_user_id") or not meta.get("user_id"):
            issues.add("draft_owner_mismatch")
        operation = meta.get("operation_id")
        if operation:
            if draft.get("desktop_scope"):
                operation = (draft_id, operation)
            if operation in operations:
                issues.add("duplicate_operation")
            operations.add(operation)
    for key, draft in drafts.items():
        run_id = draft.get("source_run_id")
        status = draft["status"]
        reservation = draft.get("reservation")
        if reservation:
            pending = reservation.get("run_id") if isinstance(reservation, dict) else None
            issues.add("reservation_pending" if pending and pending in links[key]
                       else "reservation_mismatch")
        if not run_id:
            if status != "editing" or links[key]:
                issues.add("run_link_missing")
        elif (run_id not in runs and not links[key] and status == "terminated"
              and ("delete", digest([source, key, run_id, draft.get("owner_user_id"),
                                     draft.get("revision")])) in decisions):
            continue
        elif run_id not in links[key] or status == "editing":
            issues.add("run_link_mismatch")
        elif len(links[key]) > 1 or (runs[run_id].get("metadata") or {}).get("previous_run_id"):
            # No mtime tie-break. Old runs require a provable, acyclic chain.
            seen = {run_id}
            while previous := (runs[run_id].get("metadata") or {}).get("previous_run_id"):
                if (previous in seen or previous not in links[key]
                        or runs[previous]["status"] not in {"completed", "failed", "terminated", "cancelled"}):
                    issues.add("unverified_run_history")
                    break
                seen.add(previous)
                run_id = previous
            if set(links[key]) != seen:
                issues.add("ambiguous_runs")
        if status in {"saved", "published"}:
            saved = draft.get("saved_template")
            if not isinstance(saved, dict) or not saved:
                issues.add("saved_template_missing")
            else:
                meta = saved.get("metadata") or {}
                if (not meta.get("private") or meta.get("source_draft_id") != key
                        or meta.get("source_run_id") != draft.get("source_run_id")
                        or meta.get("owner_user_id") != draft.get("owner_user_id")):
                    issues.add("saved_template_mismatch")
        if draft.get("desktop_scope"):
            if status == "published":
                proof = draft.get("published_template") or {}
                recorded = local_templates.pop((key, proof.get("operation_id")), None)
                if not recorded or any(proof.get(k) != recorded[k] for k in recorded):
                    issues.add("template_link_mismatch")
            for rid in links[key]:
                meta = runs[rid].get("metadata") or {}
                op = draft.get("decisions", {}).get(meta.get("operation_id")) or {}
                if (meta.get("desktop_scope") != draft["desktop_scope"] or op.get("run_id") != rid
                        or op.get("binding") != meta.get("draft_binding")):
                    issues.add("run_link_mismatch")
        elif published is not None:
            identifier = (key, draft.get("owner_user_id"), draft.get("source_run_id"))
            if (status == "published") != (identifier in published):
                issues.add("template_link_mismatch")
            published.pop(identifier, None)
    if local_templates:
        issues.add("orphan_private_template")
    for row in swarms.values():
        if not row.get("session_id") or not isinstance(row.get("events"), list):
            issues.add("invalid_swarm")
    return {"drafts": len(drafts), "runs": len(runs), "swarms": len(swarms)}, issues


def _mount(path, sources):
    if not path.is_absolute():
        raise Blocked("unmapped_partition")
    path = path.resolve()
    matches = [(label, path.relative_to(base)) for label, base in sources.items()
               if path.is_relative_to(base)]
    if len(matches) != 1:
        raise Blocked("unmapped_partition")
    label, relative = matches[0]
    return (Path(label) / relative).as_posix()


def _native_tracker_copy(db, path, name, sources):
    """Identify a legacy private input by its job marker AND its original partition."""
    if not re.fullmatch(
        r"data/\.tcode/native-jobs/native-[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}"
        r"/work/tmp/shared_tracker\.sqlite", name,
    ):
        return None
    from ..workspace_lifecycle import managed_workspace_storage_root

    rows = db.execute("SELECT scope_id,workdir FROM task_runtime_imports LIMIT 2").fetchall()
    if len(rows) != 1:
        return None
    scope, original = rows[0]
    try:
        marker = read_json(path.parents[2].with_suffix(".json"))
        base = managed_workspace_storage_root(sources["data"])
        workdir = Path(original)
        if not base or not workdir.is_absolute() or workdir != workdir.resolve():
            return None
        owner = workdir.relative_to(base).parts
        if len(owner) != 3 or marker != dict(zip(("tenant_id", "user_id", "workspace_id"), owner)):
            return None
        return _mount(workdir, sources), scope, original
    except (Blocked, ValueError):
        return None


def _tasks(db, name, sources, partitions, counts, issues):
    from ..runtime.shared_tracker import SharedTracker
    from ..runtime import task_runtime_db as store
    for scope, original in db.execute("SELECT scope_id,workdir FROM task_runtime_imports"):
        try:
            workdir = _mount(Path(original), sources)
            expected = _mount(SharedTracker.db_path(original).resolve(), sources)
        except Blocked:
            issues.add("unmapped_partition")
            continue
        if name != expected or workdir in partitions:
            issues.add("partition_conflict")
            continue
        partitions[workdir] = {"database": name, "scope": scope, "original": original}
        counts["partitions"] += 1
        for row in db.execute("SELECT * FROM task_runtime_records WHERE scope_id=?", (scope,)):
            key = row["runtime_id"]
            record = store.get_record(db, scope, key)
            if record is None:
                issues.add("missing_task_body")
                continue
            counts["tasks"] += 1
            owner = store.owner_from_metadata(record.get("metadata") or {})
            if (any(record.get(k, "") != row[k] for k in ("runtime_id", "session_id", "status"))
                    or any(row[k] != v for k, v in owner.items())
                    or (record.get("tracker_task_id") or "") != (row["tracker_task_id"] or "")):
                issues.add("task_identity_mismatch")
            references = {r[0] for r in db.execute(
                "SELECT reference FROM task_runtime_references WHERE scope_id=? AND runtime_id=?",
                (scope, key),
            )}
            if references != store.reference_values(record):
                issues.add("task_reference_mismatch")
            counts["references"] += len(references)
            events = store.event_page(db, scope, key, 0, -1)
            counts["events"] += len(events)
            if (not events or record.get("event_count") != len(events)
                    or record.get("last_event_id") != events[-1][1].get("event_id")
                    or len({e.get("event_id") for _, e in events}) != len(events)
                    or any(seq != i or event.get("runtime_id") != key
                           or event.get("session_id", "") != row["session_id"]
                           for i, (seq, event) in enumerate(events, 1))):
                issues.add("task_event_mismatch")
            if row["tracker_task_id"]:
                tracker = db.execute(
                    "SELECT * FROM tracker_tasks WHERE task_id=?", (row["tracker_task_id"],)
                ).fetchone()
                if not tracker or tracker["session_id"] != row["session_id"]:
                    issues.add("tracker_link_mismatch")
                    continue
                payload = json.loads(tracker["submit_input_json"])
                workspace = json.loads(tracker["workspace_json"])
                if any(v and workspace.get(k) != v for k, v in owner.items()):
                    issues.add("tracker_owner_mismatch")
                for obj in (payload, workspace, payload.get("workspace", {}), payload.get("protein_run", {})):
                    if not isinstance(obj, dict):
                        issues.add("tracker_location_mismatch")
                        continue
                    for field in ("workdir", "control_workdir"):
                        if not obj.get(field):
                            continue
                        try:
                            location = _mount(Path(obj[field]), sources)
                        except Blocked:
                            issues.add("tracker_location_mismatch")
                            continue
                        if location not in {"data", workdir} and workdir != "data":
                            issues.add("tracker_location_mismatch")


def _sdk(db, name, files, counts, issues, root, tables):
    base = Path(name).parent
    identity = [row[0] for row in db.execute("SELECT id FROM identity")]
    if len(identity) != 1 or not identity[0]:
        issues.add("artifact_identity_missing")
    blobs = set()
    for row in db.execute("SELECT artifact_id,size,sha256 FROM files"):
        blobs.add(row[0])
        key = (base / row[0]).as_posix()
        entry = files.get(key, {})
        if entry.get("size") != row[1] or entry.get("digest") != row[2]:
            issues.add("artifact_mismatch")
        counts["artifacts"] += 1
    for rel, identifier in db.execute("SELECT path,artifact_id FROM named_files"):
        if Path(rel).is_absolute() or ".." in Path(rel).parts or identifier not in blobs:
            issues.add("named_copy_mismatch")
            continue
        original = files.get((base / identifier).as_posix())
        named = files.get((base / "files" / rel).as_posix())
        if os.name != "nt" and (not named or not original or named["digest"] != original["digest"]
                                or named["mode"] & 0o222):
            issues.add("named_copy_mismatch")
    if "storage_namespace" in tables:
        namespace = [r[0] for r in db.execute("SELECT owner FROM storage_namespace")]
        expected = base.name if base.parent.name in {".personal-files", "owners"} else ""
        marker = root / base / ".initialized"
        if (namespace != [expected] or len(identity) != 1 or not marker.is_file()
                or marker.stat().st_size > 64 or marker.read_bytes() != identity[0].encode("ascii")):
            issues.add("artifact_identity_mismatch")
    if "space_transfers" in tables:
        try:
            from ..artifact_sdk import sdk
            sdk()
            from tcode_artifacts.space_store import inspect_transfers
            indexed = {key: (size, sha) for key, size, sha in db.execute("SELECT artifact_id,size,sha256 FROM files")}
            staged = inspect_transfers(db, root / base, indexed)
            counts["retained_artifact_files"] += len(staged)
            blobs.update(staged)
            for state, n in db.execute("SELECT state,count(*) FROM space_transfers GROUP BY state"):
                counts["file_transfers_" + state] += n
            counts["file_jobs"] += db.execute("SELECT count(*) FROM space_jobs").fetchone()[0]
            counts["file_pins"] += db.execute("SELECT count(*) FROM space_pins").fetchone()[0]
        except (ValueError, KeyError, OSError, TypeError, ImportError, IndexError):
            issues.add("artifact_transfer_mismatch")
    for entry in files:
        item = Path(entry)
        if item.parent == base:
            if item.name.startswith("art-") and item.name not in blobs:
                issues.add("unregistered_blob")
            if item.name.startswith((".named-", ".upload-")):
                issues.add("artifact_staging_pending")
    return identity[0] if len(identity) == 1 else None


def inventory(root: Path, sources: dict, files: dict, *, previous=None,
              decisions: frozenset = frozenset(), control=None) -> dict:
    """Build the private source-to-partition map, exposing only counts to R0."""
    from ..session import preflight

    counts, issues = Counter(), set()
    parts, owners, published, services = {}, {}, {}, {}
    native_copies = []
    site_services, file_registries = {}, {}
    if (control and control.scope.get('site_compute')) or 'data/.tcode/site-compute.sqlite3' in files:
        if control:
            from .compute import inventory as jobs_inventory
            jobs_inventory(root/'data',control,counts,issues)
        else:
            issues.add('compute_receipts_unverified')
    for name, item in files.items():
        path = root / name
        if name.startswith("templates") and path.suffix == ".json":
            template = read_json(path)
            metadata = template.get("metadata") or {}
            if metadata.get("private"):
                key = tuple(metadata.get(k) for k in ("source_draft_id", "owner_user_id", "source_run_id"))
                if not all(key) or key in published:
                    issues.add("unverified_private_template")
                published[key] = name
                counts["private_templates"] += 1
            counts["templates"] += 1
        if not item.get("db"):
            continue
        counts["databases"] += 1
        with immutable(path) as db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            mirror = None
            if "task_runtime_imports" in tables:
                mirror = _native_tracker_copy(db, path, name, sources)
                if mirror:
                    native_copies.append(mirror)
                else:
                    _tasks(db, name, sources, parts, counts, issues)
            if "tracker_tasks" in tables and not mirror:
                counts["tracker_tasks"] += db.execute("SELECT count(*) FROM tracker_tasks").fetchone()[0]
                for table in ("tracker_task_events", "tracker_reviews"):
                    counts[table] += db.execute("SELECT count(*) FROM " + table).fetchone()[0]
                if db.execute("SELECT 1 FROM tracker_reviews r WHERE r.task_id <> '' AND NOT EXISTS "
                              "(SELECT 1 FROM tracker_tasks t WHERE t.task_id = r.task_id)").fetchone():
                    issues.add("tracker_review_unlinked")
            if path.name == "sessions.sqlite" and "sessions" in tables:
                counts["sessions"] += db.execute("SELECT count(*) FROM sessions").fetchone()[0]
            if path.name == "artifacts.sqlite3" and "files" in tables:
                services[Path(name).parent.as_posix()] = _sdk(db, name, files, counts, issues, root, tables)
                if "file_owners" in tables:
                    file_registries[Path(name).parent] = dict(db.execute("SELECT id,context FROM file_owners"))
            if path.name == "auth.sqlite" and "site_file_identity" in tables:
                registered = list(db.execute("SELECT service,instance FROM site_file_identity"))
                if (len(registered) != 1 or "site_identity" not in tables or not db.execute(
                        "SELECT 1 FROM site_identity WHERE singleton=1 AND instance=?", (registered[0][1],)
                        ).fetchone()):
                    issues.add("site_file_identity_missing")
                else:
                    site_services[Path(name).parent / "site-files"] = tuple(registered[0])
            if "desktop_file_copies" in tables:
                counts["desktop_file_copies"] += db.execute("SELECT count(*) FROM desktop_file_copies").fetchone()[0]
                if db.execute("""SELECT 1 FROM desktop_file_copies c LEFT JOIN desktop_file_delivery d
                    USING(signature) WHERE d.operation IS NULL""").fetchone():
                    issues.add("file_delivery_unlinked")
            if path.name == "users.sqlite3" and path.parent.name == ".auth":
                owners[Path(name).parents[1].as_posix()] = {row[0] for row in db.execute(
                    "SELECT owner FROM users UNION SELECT owner FROM job_grants UNION SELECT owner FROM compute_accounts"
                )}
    for name, item in files.items():
        if "upload" in Path(name).parts[:-1]:
            continue
        if item.get("directory") and Path(name).name in {".personal-files", ".personal-service"}:
            owners.setdefault(Path(name).parent.as_posix(), set())
        if item.get("directory") and Path(name).name == ".tcode":
            work = (root / name).parent
            local, failures = workflows(work, published, source=work.relative_to(root).as_posix(),
                                        decisions=decisions)
            counts.update(local)
            issues.update(failures)
            if preflight.scan(str(work)):
                issues.add("session_recovery_required")
    if published:
        issues.add("orphan_private_template")
    # File order is arbitrary. Never use a job input as a replacement for a
    # missing or re-created tracker. Snapshot integrity covers all physical copies.
    for key, scope, original in native_copies:
        primary = parts.get(key)
        if not primary or primary["scope"] != scope or primary["original"] != original:
            issues.add("partition_conflict")
        else:
            counts["native_tracker_copies"] += 1
    previous = previous or {}
    for key, identity in previous.get("services", {}).items():
        if services.get(key) != identity:
            issues.add("artifact_service_changed")
    if set(previous.get("partitions", {})) - set(parts):
        issues.add("missing_partition")
    for key, entry in parts.items():
        if key in previous.get("partitions", {}) and previous["partitions"][key] != entry:
            issues.add("partition_changed")
        if not (root / key).is_dir():
            issues.add("partition_workdir_missing")
    for registry, registered in file_registries.items():
        area = registry.parent
        if registry.name == ".personal-service":
            if set(registered) - owners.get(area.as_posix(), set()):
                issues.add("unknown_artifact_owner")
        elif registry.name == "service" and area not in site_services:
            issues.add("site_file_identity_missing")
    for area, (service_id, instance) in site_services.items():
        registry = area / "service"
        marker = root / area / ".file-service"
        if (area != Path("data/.tcode/site-files") or not marker.is_file()
                or marker.stat().st_size > 64 or marker.read_bytes() != service_id.encode("ascii")):
            issues.add("site_file_identity_missing")
        registered = file_registries.get(registry, {})
        if services.get(registry.as_posix()) != service_id or registry not in file_registries:
            issues.add("site_file_registry_missing")
        folder = root / area / "owners"
        found = {p.name for p in folder.iterdir()} if folder.is_dir() else set()
        if found != set(registered):
            issues.add("site_file_owner_mismatch")
        for owner, context in registered.items():
            try:
                from ..artifact_sdk import sdk
                sdk()
                from tcode_artifacts.space import fingerprint
                tenant, user = json.loads(context)
                if (owner != fingerprint(instance, tenant, user)
                        or services.get((area / "owners" / owner).as_posix()) != service_id):
                    issues.add("site_file_owner_mismatch")
            except (ImportError, TypeError, ValueError):
                issues.add("site_file_owner_mismatch")
        counts["site_file_owners"] += len(registered)
    for name in set(owners) | set(previous.get("owners", {})):
        registered = owners.setdefault(name, set())
        folder = root / name / ".personal-files"
        on_disk = {p.name for p in folder.iterdir()} if folder.is_dir() else set()
        known = registered | on_disk | set(previous.get("owners", {}).get(name, []))
        if not (root / name / ".auth/users.sqlite3").is_file():
            issues.add("personal_identity_missing")
        if not (root / name / ".personal-service/artifacts.sqlite3").is_file():
            issues.add("personal_service_missing")
        service_id = services.get(name + "/.personal-service")
        for owner in known:
            if not re.fullmatch(r"[a-zA-Z0-9_-]+", owner) or owner not in registered:
                issues.add("unknown_artifact_owner")
            elif not (folder / owner / "artifacts.sqlite3").is_file():
                proof = digest(["unused", name, service_id, owner])
                if (("decision", proof) not in decisions or owner in on_disk
                        or name + "/.personal-files/" + owner in previous.get("services", {})):
                    issues.add("owner_store_unconfirmed")
                else:
                    counts["unused_owners_confirmed"] += 1
            elif not service_id or services.get(name + "/.personal-files/" + owner) != service_id:
                issues.add("artifact_service_mismatch")
        counts["personal_owners"] += len(known)
        owners[name] = sorted(known)
    return {"partitions": parts, "owners": owners, "services": services,
            "counts": dict(counts), "issues": sorted(issues)}


def read_task(copy: Path, manifest: dict, *, workspace: Path, owner: tuple[str, str, str],
              runtime_id: str) -> dict:
    """Use a trusted current owner, never the path or partition number as authority."""
    from ..runtime import task_runtime_db as store

    if any(not field for field in owner) or len(owner) != 3:
        raise Blocked("owner_required")
    if manifest["inventory"]["issues"] or _files(copy) != manifest["files"]:
        raise Blocked("unverified_copy")
    try:
        key = workspace.resolve(strict=True).relative_to(copy.resolve(strict=True)).as_posix()
        location = manifest["inventory"]["partitions"][key]
    except (ValueError, KeyError, FileNotFoundError) as exc:
        raise Blocked("unmapped_partition") from exc
    with immutable(copy / location["database"]) as db:
        scope = location["scope"]
        row = db.execute(
            "SELECT session_id FROM task_runtime_records JOIN task_runtime_imports USING(scope_id) "
            "WHERE workdir=? AND scope_id=? AND runtime_id=? AND tenant_id=? AND user_id=? AND workspace_id=?",
            (location["original"], scope, runtime_id, *owner),
        ).fetchone()
        if not row:
            raise Blocked("task_unavailable")
        record = store.get_record(db, scope, runtime_id)
        if not record or record.get("session_id") != row[0]:
            raise Blocked("task_link_mismatch")
        refs = db.execute("SELECT reference FROM task_runtime_references "
                          "WHERE scope_id=? AND runtime_id=? ORDER BY reference", (scope, runtime_id))
        return {"record": record, "references": [r[0] for r in refs],
                "events": store.event_page(db, scope, runtime_id, 0, -1)}


def template_difference(installation: Path, release_manifest: dict) -> dict[str, list[str]]:
    """Only release-listed files with matched digests can be treated as built-ins."""
    current = _files(installation)
    return {
        "missing": sorted(set(release_manifest) - set(current)),
        "quarantine": sorted(name for name in current if current[name] != release_manifest.get(name)),
    }
