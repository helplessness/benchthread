"""Stopped-site snapshots. Raw evidence is never opened by SQLite.

The operator stops any external writers first. Capture, preparation, read-only
inspection and materialization into an unused destination are separate steps.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import stat
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

from .guard import Control
from .paths import Blocked, digest, ensure_private, exclusive, read_json, sync_dir, targets, write_json

_LOGS = ("-wal", "-journal", "-shm")
_HEADER = b"SQLite format 3\x00"
_BUNDLE = "templates-installed"


def _payload(path: Path, relative: Path) -> bool:
    """Never checkpoint user input or an SDK blob, regardless of its header."""
    if "upload" in relative.parts[:-1]:
        return True
    if path.name.startswith("art-") and (path.parent / "artifacts.sqlite3").is_file():
        return True
    for i, part in enumerate(reversed(relative.parts)):
        if part == "files" and (path.parents[i] / "artifacts.sqlite3").is_file():
            return True
    return False


def _empty_lock(path: Path, size: int) -> bool:
    # Feishu uses BEGIN EXCLUSIVE on dedicated zero-length SQLite lock files.
    # Only the corresponding real store can authorize this exception.
    if size != 0:
        return False
    if path.name == "manager-lock.sqlite" and path.parent.name == "feishu-integrations":
        return (path.parent / "settings.sqlite").is_file()
    return (path.parent.name == ".tcode" and path.match("feishu-cli_*.lock.sqlite")
            and path.with_name(path.name.removesuffix(".lock.sqlite") + ".sqlite").is_file())


def _stamp(path: Path):
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise Blocked("unsafe_backup_member")
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _files(root: Path) -> dict:
    if not root.is_dir() or root.is_symlink():
        raise Blocked("snapshot_root_missing")
    result = {}

    def visit(path):
        key = path.relative_to(root).as_posix()
        if stat.S_ISDIR(path.lstat().st_mode):
            result[key] = {"directory": True}
            for name in sorted(path.iterdir()):
                visit(name)
            return
        before = _stamp(path)
        with path.open("rb") as stream:
            header = stream.read(16)
            stream.seek(0)
            checksum = hashlib.file_digest(stream, "sha256").hexdigest()
        if before != _stamp(path):
            raise Blocked("source_changed")
        result[key] = {"size": before[2], "digest": checksum,
                       "db": header == _HEADER and not _payload(path, Path(key)),
                       "mode": path.lstat().st_mode & 0o777}
    visit(root)
    return result


def _sync_copy(source: Path, target: Path):
    source, target = Path(source), Path(target)
    with source.open("rb") as src, target.open("xb") as dst:
        shutil.copyfileobj(src, dst, length=1024 * 1024)
        dst.flush()
        os.chmod(target, os.fstat(src.fileno()).st_mode & 0o777)
        os.fsync(dst.fileno())
    return target


def _copy(source: Path, target: Path, expected: dict) -> None:
    if _files(source) != expected:
        raise Blocked("source_changed")
    shutil.copytree(source, target, copy_function=_sync_copy, symlinks=True)
    if _files(target) != expected or _files(source) != expected:
        raise Blocked("copy_mismatch")


@contextmanager
def immutable(path: Path):
    """Only for independently sealed files without recovery sidecars."""
    before = _stamp(path)
    if sqlite3.sqlite_version_info < (3, 22, 0) or any(
        os.path.lexists(str(path) + suffix) for suffix in _LOGS
    ):
        raise Blocked("database_not_sealed")
    uri = path.resolve(strict=True).as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("PRAGMA trusted_schema=OFF")
        yield db
    if _stamp(path) != before:
        raise Blocked("database_changed")


def _integrity(db) -> None:
    if ([r[0] for r in db.execute("PRAGMA integrity_check")] != ["ok"]
            or db.execute("PRAGMA foreign_key_check").fetchone()):
        raise Blocked("database_integrity")


def _prepare(raw: Path, prepared: Path, source: dict) -> dict:
    # Copy the entire evidence set before the first writable open. A separate
    # backup target can be sealed even for a DB whose last commit is in WAL.
    import tempfile
    with tempfile.TemporaryDirectory(dir=prepared.parent, prefix="stage-") as tmp:
        stage = Path(tmp) / "copy"
        _copy(raw, stage, source)
        prepared.mkdir(mode=0o700)
        logs = {name + suffix for name, item in source.items() if item.get("db")
                for suffix in _LOGS}
        for name, item in sorted(source.items()):
            out = prepared / name
            if item.get("directory"):
                out.mkdir(exist_ok=True, mode=0o700)
                continue
            if name in logs:
                continue
            if not item["db"]:
                if (name.endswith((".sqlite", ".sqlite3", *_LOGS))
                        and not _payload(raw / name, Path(name))
                        and not _empty_lock(raw / name, item["size"])):
                    raise Blocked("unrecognized_database_or_log")
                _sync_copy(raw / name, out)
                continue
            # Published ontology bundles bind the exact SQLite bytes in their
            # manifest. A backup() changes header counters even for a quiet DB.
            if (name.startswith("data/.tcode/ontology/public-system/public/releases/")
                    and name.endswith("/entities.sqlite")):
                with immutable(stage / name) as checked:
                    _integrity(checked)
                _sync_copy(raw / name, out)
                continue
            working = stage / name
            # Only the disposable staging database may be checkpointed.
            # Do not add write access to an original or to a restored SDK blob.
            for entry in [working, *(Path(str(working) + suffix) for suffix in _LOGS)]:
                if entry.is_file():
                    entry.chmod(0o600)
            uri = working.as_uri() + "?mode=rw"
            with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("PRAGMA temp_store=MEMORY")
                busy, total, copied = db.execute("PRAGMA wal_checkpoint(FULL)").fetchone()
                if busy or copied != total:
                    raise Blocked("checkpoint_incomplete")
                _integrity(db)
                with closing(sqlite3.connect(out)) as sealed:
                    db.backup(sealed)
                    sealed.execute("PRAGMA journal_mode=DELETE")
            with immutable(out) as checked:
                _integrity(checked)
            os.chmod(out, item["mode"])
        if _files(raw) != source:
            raise Blocked("evidence_changed")
        return _files(prepared)


def _sources(control: Control, extra: dict[str, Path]) -> dict[str, Path]:
    import re

    roots = {"data": control.root}
    for key, path in extra.items():
        if (not re.fullmatch(r"(sdk|templates|external)[a-zA-Z0-9_-]*", key)
                or path.is_symlink() or not path.is_dir()):
            raise Blocked("invalid_backup_root")
        roots[key] = path.resolve(strict=True)
    for label, path in roots.items():
        if any(other == path or other in path.parents or path in other.parents
               for key, other in roots.items() if key != label):
            raise Blocked("overlapping_backup_roots")
        if any(other == path or other in path.parents or path in other.parents
               for other in (control.directory.parent, control.registry)):
            raise Blocked("controls_inside_backup")
    # Do not chase symlinks or silently omit an override outside the instance.
    # Operators must register a containing directory including WAL and objects.
    for label, path in targets(control.root).items():
        if label in {"CONFIG_ROOT", "TCODE_MCP_CONFIG", "TCODE_ENV_FILE", "TMPDIR",
                     "WORKER_LOG_DIR", "PROCESS_REGISTRY_FILE", "TRACKER_API_TOKEN_FILE"}:
            continue
        if path.exists() and not any(path.is_relative_to(p) for p in roots.values()):
            raise Blocked("external_root_required")
    return roots


def _installed() -> Path:
    return Path(__file__).resolve().parents[1] / "workflow/templates"


def with_templates(root: Path, extra: dict[str, Path] | None = None) -> dict[str, Path]:
    """Reserve the built-in label for the bundle distributed with this runtime."""
    sources = dict(extra or {})
    if _BUNDLE in sources:
        raise Blocked("invalid_backup_root")
    templates = _installed()
    if templates.is_dir() and not templates.is_relative_to(root):
        if templates.resolve() != templates:
            raise Blocked("invalid_backup_root")
        sources[_BUNDLE] = templates
    return sources


def _template_ref(files: dict) -> str:
    return digest({k: v for k, v in files.items() if k.startswith(_BUNDLE + "/")})


def _bundle_matches(control: Control, path: Path | None, files: dict) -> bool:
    """Only the running release's immutable bundle can follow a changed install prefix."""
    if path != _installed():
        return False
    expected = control.scope.get("installed_templates")
    if expected:
        return expected == _template_ref(files)
    # Older controls pinned the whole manifest. Never trust an arbitrary surviving
    # directory at the previous location or pick one of several conflicting copies.
    refs = set()
    for token in control.scope.get("snapshots", {}):
        try:
            _, prior = _manifest(control, token)
        except (Blocked, OSError, ValueError, KeyError):
            return False
        if prior["sources"] == control.scope["sources"] and not prior["inventory"]["issues"]:
            refs.add(_template_ref(prior["files"]))
    return refs == {_template_ref(files)}


def capture(control: Control, *, freeze: bool, extra: dict[str, Path] | None = None) -> str:
    if control.fd is None or control.lease is None:
        raise Blocked("owner_required")
    roots = _sources(control, extra or {})
    token = uuid.uuid4().hex
    if freeze:
        recovery = control.scope.get("recovery")
        if (recovery and recovery["boundary"] == control.state["boundary_ref"]
                and control.state["admission"] != "normal"):
            raise Blocked("recovery_in_progress")
        # The OFF intent survives an interruption at any later point.
        control.change(mode="OFF", admission="closed", cycle=control.state["cycle"] + 1,
                       dispatch_epoch=control.state["dispatch_epoch"] + 1,
                       scope={"preparing": token})
    else:
        control.require_normal()
    directory = control.directory / "snapshots" / token
    ensure_private(directory)
    before = {k: _files(path) for k, path in roots.items()}
    raw = directory / "raw"
    raw.mkdir(mode=0o700)
    for key, src in roots.items():
        _copy(src, raw / key, before[key])
    if before != {k: _files(path) for k, path in roots.items()}:
        raise Blocked("source_changed")
    original = _files(raw)
    write_json(directory / "original.json", original)
    prepared = directory / "sealed"
    clean = _prepare(raw, prepared, original)
    from .inventory import inventory
    decisions = frozenset((a["kind"], a["fact_ref"]) for a in control.actions()
                          if a["phase"] == "confirmed" and a["kind"] in {"delete", "decision"})
    report = inventory(prepared, roots, clean, previous=control.scope.get("inventory"),
                       decisions=decisions, control=control)
    if any(roots.get(name) != Path(original)
           and not (name == _BUNDLE and _bundle_matches(control, roots.get(name), clean))
           for name, original in control.scope.get("sources", {}).items()):
        report["issues"] = sorted(set(report["issues"]) | {"source_root_changed"})
    if control.scope.get("sessions") and not control.scope["dirty"]:
        from ..session import preflight
        if preflight.scan(str(prepared / "data"), boundary=control.scope["sessions"]):
            report["issues"] = sorted(set(report["issues"]) | {"session_boundary_mismatch"})
    manifest = {
        "format": 1, "root": control.key, "instance": control.state["instance_id"],
        "cycle": control.state["cycle"], "snapshot": token, "sqlite": sqlite3.sqlite_version,
        "sources": {k: str(v) for k, v in roots.items()}, "original": digest(original),
        "files": clean, "inventory": report,
    }
    write_json(directory / "manifest.json", manifest)
    ref = digest(manifest)
    scope = {"snapshots": {**control.scope.get("snapshots", {}), token: ref}}
    if not report["issues"]:
        scope["inventory"] = {key: report[key] for key in ("partitions", "owners", "services")}
        scope["sources"] = manifest["sources"]
        if roots.get(_BUNDLE) == _installed():
            scope["installed_templates"] = _template_ref(clean)
    if freeze:
        scope.update(preparing=None, dirty=False, owner_pid=None)
        control.change(mode="R0", admission="closed", snapshot_ref=token,
                       boundary_ref=ref, scope=scope)
    else:
        control.change(scope=scope)
    return token


def _manifest(control: Control, token: str) -> tuple[Path, dict]:
    ref = control.scope.get("snapshots", {}).get(token)
    if not ref or not token.isalnum() or len(token) != 32:
        raise Blocked("unregistered_snapshot")
    directory = control.directory / "snapshots" / token
    if directory.is_symlink() or directory.parent.is_symlink():
        raise Blocked("unsafe_snapshot")
    data = read_json(directory / "manifest.json")
    if (digest(data) != ref or data["format"] != 1 or data["snapshot"] != token
            or data["instance"] != control.state["instance_id"] or data["root"] != control.key):
        raise Blocked("manifest_mismatch")
    return directory, data


def verified(control: Control, snapshot: str | None = None) -> tuple[Path, dict]:
    if control.fd is None:
        raise Blocked("owner_required")
    control.read()
    directory, data = _manifest(control, snapshot or control.state["snapshot_ref"])
    sealed = directory / "sealed"
    if (_files(sealed) != data["files"] or digest(_files(directory / "raw")) != data["original"]
            or digest(read_json(directory / "original.json")) != data["original"]):
        raise Blocked("snapshot_incomplete")
    return sealed, data


def inspect_snapshot(control: Control, snapshot: str | None = None) -> dict:
    sealed, data = verified(control, snapshot)
    for name, item in data["files"].items():
        if item.get("db"):
            with immutable(sealed / name) as db:
                _integrity(db)
    if _files(sealed) != data["files"]:
        raise Blocked("read_side_effect")
    report = data["inventory"]
    return {**control.status(), "mode": "R0", "admission": "closed",
            "source_cycle": data["cycle"], "boundary_match": digest(data) == control.state["boundary_ref"],
            "snapshot": data["snapshot"], "sqlite": data["sqlite"],
            "counts": report["counts"], "issues": report["issues"],
            "disabled": ["http", "websocket", "scheduler", "computer", "browser", "egress"]}


def restore_copy(control: Control, destination: Path, snapshot: str | None = None) -> Path:
    """Materialize only into a new, private offline directory. Never restore in place."""
    sealed, data = verified(control, snapshot)
    target = destination.expanduser().absolute()
    canonical = target.resolve()
    if (os.path.lexists(target) or not target.parent.is_dir() or any(
            canonical.is_relative_to(p) for p in (
                *map(Path, data["sources"].values()), control.directory.parent, control.registry
            ))):
        raise Blocked("unsafe_restore_target")
    control.check_destination(canonical)
    import tempfile
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".restore-") as tmp:
        stage = Path(tmp) / "candidate"
        _copy(sealed, stage, data["files"])
        with exclusive(control.registry, directory=True, existing=True):
            if os.path.lexists(target) or target.resolve() != canonical:
                raise Blocked("restore_target_changed")
            control.check_destination(canonical)
            stage.rename(target)
            sync_dir(target.parent)
    return target
