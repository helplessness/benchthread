"""Physical instance reservations. Only cooperating local processes, no network FS."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


class Blocked(RuntimeError):
    """The reason identifier is safe to expose without paths or credentials."""


def digest(value: object) -> str:
    encoded = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("ascii")).hexdigest()


def uid() -> int:
    return os.geteuid() if hasattr(os, "geteuid") else 0


def require_root(path: str | Path | None) -> Path:
    if not path or not str(path).strip():
        raise Blocked("root_required")
    root = Path(path).expanduser().resolve()
    if root == root.parent or (root.exists() and not root.is_dir()):
        raise Blocked("invalid_root")
    return root


def sync_dir(path: Path) -> None:
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def write_json(path: Path, data: object, *, shared: bool = False) -> None:
    # Only public, opaque fingerprints go into a shared host reservation.
    fd, tmp = tempfile.mkstemp(prefix=".writing-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, sort_keys=True, separators=(",", ":"))
            stream.flush()
            if shared and os.name != "nt":
                os.fchmod(fd, 0o644)
            os.fsync(fd)
        os.replace(tmp, path)
        sync_dir(path.parent)
    finally:
        Path(tmp).unlink(missing_ok=True)


def read_json(path: Path) -> dict:
    try:
        if not stat.S_ISREG(path.lstat().st_mode) or path.stat().st_nlink != 1:
            raise Blocked("untrusted_record")
        data = json.loads(path.read_bytes())
        if not isinstance(data, dict):
            raise Blocked("invalid_record")
        return data
    except (OSError, ValueError) as exc:
        raise Blocked("missing_or_damaged_record") from exc


@contextmanager
def exclusive(path: Path, *, directory: bool = False, existing: bool = False) -> Iterator[int]:
    # On POSIX the provisioned directory itself serializes different service users.
    if os.name == "nt":
        import msvcrt
        if directory:
            path = path / "registry.lock"
        fd = os.open(path, os.O_RDWR | (0 if existing else os.O_CREAT), 0o600)
    else:
        import fcntl
        flags = os.O_DIRECTORY if directory else os.O_RDONLY if existing else os.O_RDWR | os.O_CREAT
        fd = os.open(path, flags | os.O_NOFOLLOW, 0o600)
    try:
        try:
            if os.name == "nt":
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_EX | (0 if directory else fcntl.LOCK_NB))
        except OSError as exc:
            raise Blocked("owner_busy") from exc
        if (not os.path.samestat(os.fstat(fd), path.lstat())
                or (not directory and os.fstat(fd).st_nlink != 1)):
            raise Blocked("reservation_changed")
        yield fd
    finally:
        os.close(fd)


def ensure_private(path: Path, *, create: bool = True) -> None:
    if path.is_symlink():
        raise Blocked("unsafe_control_directory")
    if create and not path.exists():
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or (os.name != "nt" and (
        info.st_uid != uid() or info.st_mode & 0o077
    )):
        raise Blocked("unsafe_control_directory")


def registry_path() -> Path:
    supplied = os.environ.get("TCODE_HOST_REGISTRY")
    if not supplied:
        return Path.home().resolve() / ".tcode-host"
    registry = Path(supplied).expanduser()
    if not registry.is_absolute() or not registry.is_dir() or registry.is_symlink():
        raise Blocked("host_registry_not_provisioned")
    info = registry.stat()
    if os.name != "nt" and (
        info.st_mode & 0o002
        or (info.st_mode & 0o020 and not info.st_mode & stat.S_ISVTX)
        or info.st_uid not in (0, uid())
    ):
        raise Blocked("untrusted_host_registry")
    return registry.resolve()


# The workspace owns all its descendants. Explicit external overrides are also
# reservations. A tracker prefix owns its directory (it produces hashed siblings).
_OVERRIDES = (
    "USER_WORKDIRS_ROOT WORKSPACE_STATE_DB AGENT_GATEWAY_DB SHARED_TRACKER_DB_PATH "
    "TRACKER_API_TOKEN_FILE WORKER_LOG_DIR PROCESS_REGISTRY_FILE SANDBOX_RUNTIME_STATE_FILE "
    "SANDBOX_RUNNER_STATE_FILE SANDBOX_JOB_LOG_ROOT SANDBOX_CONFLICT_ROOT "
    "SANDBOX_SNAPSHOT_ROOT SANDBOX_WORKSPACE_ROOT SANDBOX_RUNNER_WORKSPACE_ROOT "
    "RESEARCH_STORE_ROOT RESEARCH_PACK_EXPORT_ROOT RESEARCH_PACK_IMPORT_ROOT "
    "WIKI_SHARES_DB ONTOLOGY_SYSTEM_ROOT ONTOLOGY_KNOWLEDGE_ROOT ONTOLOGY_PRIVATE_ROOT "
    "ONTOLOGY_PLUGIN_ROOT FILE_IO_RESULT_ROOT PLUGIN_RUNTIME_ROOT CONFIG_ROOT "
    "JOB_PROTOCOL_STATE_DIR AGENT_WORKSPACE_ROOT"
).split()


def targets(root: Path) -> dict[str, Path]:
    env = os.environ
    paths = {"workdir": root, "control": root / ".tcode"}
    # A directory reservation alone does not cover a link placed inside it.
    # Check only state locations. Do not traverse arbitrary user uploads here.
    desktop_paths = {}
    if env.get("TCODE_DESKTOP_MANAGED") == env.get("TCODE_DESKTOP_SINGLE_USER") == "1":
        desktop_paths = {"TCODE_MCP_CONFIG": ".tcode/desktop-mcp.effective.json",
                         "PLUGIN_RUNTIME_ROOT": ".tcode/plugin-workers"}
    for relative in (".tcode", *desktop_paths.values(), "tmp", "workdirs", ".tcode/runtime", ".tcode/workflow",
                     ".tcode/session_events", ".tcode/sessions", ".tcode/agent-gateway.sqlite3",
                     ".tcode/auth.sqlite", ".tcode/sessions.sqlite", ".tcode/workspaces.sqlite3",
                     ".tcode/research-control.sqlite3",
                     ".tcode/job-protocol", ".tcode/job-protocol/tcode-jobs.sqlite3",
                     ".tcode/site-compute.sqlite3", ".tcode/scheduled_tasks.sqlite", "tmp/kanban.sqlite", "tmp/shared_tracker.sqlite"):
        item = root / relative
        if item.is_symlink() or (item.is_file() and item.stat().st_nlink != 1):
            raise Blocked("linked_control")
    for name in _OVERRIDES:
        raw = (env.get("TCODE_" + name) or "").strip()
        if not raw:
            continue
        path = Path(raw).expanduser()
        if not path.is_absolute():
            if name.startswith("RESEARCH_") or name in {"WORKSPACE_STATE_DB", "USER_WORKDIRS_ROOT"}:
                path = root / path
            else:
                raise Blocked("absolute_override_required")
        paths[name] = path.resolve()
        if name == "SHARED_TRACKER_DB_PATH":
            paths["derived_trackers"] = path.resolve().parent
    for name in ("TCODE_ENV_FILE", "TCODE_MCP_CONFIG"):
        raw = env.get(name)
        if raw and raw != os.devnull:
            paths[name] = Path(raw).expanduser().resolve()
    # A provisioned host assigns an explicit temp directory per service user.
    # A personal Mac may share the OS temp parent across isolated app profiles.
    if env.get("TCODE_HOST_REGISTRY"):
        if not env.get("TMPDIR"):
            raise Blocked("site_temp_required")
        paths["TMPDIR"] = Path(env["TMPDIR"]).expanduser().resolve()
    for label, path in paths.items():
        if path == path.parent:
            raise Blocked("invalid_reservation")
        if path.exists():
            info = path.stat()
            if stat.S_ISREG(info.st_mode):
                if info.st_nlink != 1:
                    raise Blocked("linked_target")
            elif not stat.S_ISDIR(info.st_mode):
                raise Blocked("unsafe_target")
            if os.name != "nt" and info.st_uid != uid():
                # The public Compose file bind-mounts host configuration
                # read-only. A writable foreign mount must still be rejected.
                config = paths.get("CONFIG_ROOT")
                if not (label in {"CONFIG_ROOT", "TCODE_MCP_CONFIG"} and config
                        and path.is_relative_to(config) and os.statvfs(path).f_flag & os.ST_RDONLY):
                    raise Blocked("wrong_owner")
    # prepare_services publishes these *after* the desktop has taken its lease.
    # Both leaves already belong to the reserved .tcode directory. Validate
    # links, owner and type above, but never fingerprint a second location for
    # the same managed file. An actual override stays in the reservation.
    for label, relative in desktop_paths.items():
        if paths.get(label) == root / relative:
            del paths[label]
    return paths


def identity(path: Path) -> list[int]:
    info = path.stat()
    return [info.st_dev, info.st_ino]


def _keys(path: Path) -> set[str]:
    # Project a not-yet-created leaf from every existing ancestor. This covers
    # aliases via bind mounts as well as ordinary symlink aliases.
    keys = {digest(os.path.normcase(str(path)))}
    for parent in (path, *path.parents):
        if parent.exists():
            keys.add(digest([identity(parent), path.relative_to(parent).parts]))
    return keys


def reservation(paths: dict[str, Path]) -> dict:
    leaves, parents = set(), set()
    for path in set(paths.values()):
        leaves.update(_keys(path))
        for parent in path.parents:
            parents.update(_keys(parent))
    return {"leaves": sorted(leaves), "parents": sorted(parents),
            "locations": digest({k: str(v) for k, v in paths.items()})}


def overlaps(left: dict, right: dict) -> bool:
    try:
        return bool(
            set(left["leaves"]).intersection(right["leaves"] + right["parents"])
            or set(right["leaves"]).intersection(left["parents"])
        )
    except (TypeError, KeyError) as exc:
        raise Blocked("invalid_reservation") from exc
