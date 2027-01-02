"""Owner-scoped logical file usage. Never accept paths or session IDs from clients."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import stat
import threading
import time
from contextlib import closing
from pathlib import Path

from fastapi import HTTPException

from .. import desktop_scope
from ..session import preflight
from ..session.events import SessionEventStore as Events
from ..session.retirement import _erase_retired
from ..session.store_sqlite import SessionSQLiteStore
from ..sqlite_runtime import connect
from . import workdirs

_slots = threading.BoundedSemaphore(3)
_BATCH = 20


class Meter:
    """Limit interactive scans. An incomplete estimate is never a quota decision."""
    def __init__(self):
        self.deadline = time.monotonic() + 8
        self.partial = False
        # Within one report, the desktop runtime contains the workspaces and
        # archive folders already measured for the account breakdown.
        self._measured = {}

    def tree(self, root):
        if time.monotonic() > self.deadline:
            self.partial = True
            return 0
        try:
            info = root.lstat()
            if root.resolve() != root or not stat.S_ISDIR(info.st_mode):
                self.partial = True
                return 0
            size = self._walk(root, info.st_dev, 0)
            if info.st_ino:
                self._measured[(info.st_dev, info.st_ino)] = size
            return size
        except FileNotFoundError:
            return 0
        except (OSError, RuntimeError):
            self.partial = True
            return 0

    def _walk(self, directory, device, depth, parent=None):
        total = 0
        fd = None
        try:
            if os.scandir in os.supports_fd:
                fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                if os.fstat(fd).st_dev != device:
                    self.partial = True
                    return 0
            with os.scandir(fd if fd is not None else directory) as entries:
                for entry in entries:
                    if time.monotonic() > self.deadline:
                        self.partial = True
                        break
                    try:
                        info = entry.stat(follow_symlinks=False)
                        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0):
                            continue
                        if info.st_dev != device or depth >= 128:
                            self.partial = True
                        elif stat.S_ISREG(info.st_mode):
                            if info.st_nlink == 1:
                                total += info.st_size
                            else:
                                self.partial = True
                        elif stat.S_ISDIR(info.st_mode):
                            previous = self._measured.get((info.st_dev, info.st_ino))
                            total += previous if previous is not None else self._walk(entry.path, device, depth + 1, fd)
                    except OSError:
                        self.partial = True
        except OSError:
            self.partial = True
        finally:
            if fd is not None:
                os.close(fd)
        return total


def _inventory(root, tenant, user):
    db = SessionSQLiteStore.db_path(root)
    if not db.exists():
        return {}
    if db.resolve() != db:
        raise HTTPException(409, "会话目录需要核对")
    result = {}
    with closing(connect(db.as_uri() + "?mode=ro", uri=True, timeout=3)) as conn:
        for sid, workspace, generation in conn.execute(
            "SELECT id,workspace_id,json_extract(metadata_json,'$.workspace_generation') "
            "FROM sessions WHERE tenant_id=? AND user_id=?", (tenant, user)
        ):
            result.setdefault(workspace, {})[sid] = generation
    return result


def _history(meter, root, sid):
    if sid in ("", ".", "..") or Events._safe_session_id(sid) != sid:
        raise ValueError("invalid session")
    path = Events.path_for(sid, workdir=root, create=False)
    if path.resolve() != path:
        raise ValueError("linked session")
    stamp = preflight._stamp(path)
    cold = sum(meter.tree(root / ".tcode" / folder / "archive" / sid)
               for folder in ("session_events", "session_revisions"))
    return stamp, cold


def _report(root, tenant, user, binding, *, review_only=False):
    root = Path(root).resolve()
    meter = Meter()
    managed = desktop_scope.managed()
    owner = dict(tenant_id=tenant, user_id=user)
    parent = workdirs.workspace_storage_root(str(root)) / tenant / user
    if parent.resolve() != parent or parent != workdirs.user_workdirs_root(str(root), **owner):
        raise HTTPException(403, "无法核对工作区目录")
    rows, candidates = [], []
    inventory = _inventory(root, tenant, user)
    entries = workdirs.list_user_workdir_entries(str(root), include_hidden=True, **owner)
    for path, state in entries:
        key = path.name
        status = state.get("status", "active")
        generation = state.get("generation", 1)
        if review_only and status != "active":
            continue
        if time.monotonic() > meter.deadline:
            meter.partial = True
            break
        ctx = workdirs.WorkspaceContext(tenant, user, key)
        try:
            if (path != parent / key or key != workdirs.sanitize_workdir_name(key)
                    or path.resolve() != path or (managed and not state)):
                meter.partial = True
                continue
            quarantine = workdirs.workspace_purge_path(str(root), ctx)
            if status == "purged" and not (path.exists() or quarantine.exists()):
                continue
            version = generation - int(status in {"purging", "purge_failed", "purged"})
            if managed:
                folder = path if path.exists() else quarantine
                if status in {"active", "deleted"} or folder.exists():
                    desktop_scope.verify_marker(folder, dict(state, generation=version))
        except (ValueError, OSError, RuntimeError):
            meter.partial = True
            continue
        files = journals = 0
        sessions = inventory.get(key, {})
        if not review_only:
            files = meter.tree(path)
            if status != "active":
                files += meter.tree(quarantine)
            for sid, gen in sessions.items():
                if time.monotonic() > meter.deadline:
                    meter.partial = True
                    break
                if managed and gen != version:
                    continue
                try:
                    stamp, cold = _history(meter, root, sid)
                    journals += stamp[2] + cold
                except (OSError, ValueError, RuntimeError):
                    meter.partial = True
        scope = (tenant, user, key, version if managed else None)
        for sid in preflight.retired_ids(root, scope) - sessions.keys():
            if time.monotonic() > meter.deadline:
                meter.partial = True
                break
            try:
                stamp, cold = _history(meter, root, sid)
                # Keep small terminal deletion records permanently.
                if not cold and stamp[2] <= 2048:
                    continue
                size = stamp[2] + cold
                if status == "active":
                    candidates.append((size, scope, sid, stamp))
                else:
                    journals += size
            except (OSError, ValueError, RuntimeError):
                meter.partial = True
        rows.append(dict(workspace_id=key, display_name=state.get("display_name") or key,
                         list_alias=state.get("list_alias") or "", generation=generation,
                         updated_at=state.get("updated_at", 0), status=status, files=files, history=journals))
    candidates.sort(reverse=True)
    batch = candidates[:_BATCH]
    token = hashlib.sha256(json.dumps([binding, batch], separators=(",", ":")).encode()).hexdigest()
    limit = os.getenv("TCODE_STORAGE_WARNING_BYTES", "")
    warning = int(limit) if limit.isascii() and limit.isdigit() and len(limit) <= 15 and not desktop_scope.local() else 0
    device = {}
    if desktop_scope.local() and not review_only:
        # Shared indexes belong to the installation. Never apportion or publish
        # them as individual members' usage on a multi-user deployment.
        databases = 0
        for filename in ("sessions.sqlite", "session_events/archive_index.sqlite3", "session_revisions/index.sqlite3"):
            for suffix in ("", "-wal", "-shm", "-journal"):
                file = root / ".tcode" / (filename + suffix)
                try:
                    info = file.lstat()
                    if file.resolve() == file and stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                        databases += info.st_size
                except FileNotFoundError:
                    pass
                except OSError:
                    meter.partial = True
        runtime = meter.tree(root)
        if meter.partial:
            # If the deadline expired while scanning workspaces, retain at least
            # the bytes already accounted for inside this runtime.
            known = databases + sum(r["history"] for r in rows) + sum(c[0] for c in candidates)
            if parent.is_relative_to(root):
                known += sum(r["files"] for r in rows)
            runtime = max(runtime, known)
        device = dict(runtime_bytes=runtime, database_bytes=databases)
    return dict(**device, workspaces=rows, partial=meter.partial, warning_bytes=warning,
                retired_bytes=sum(c[0] for c in candidates), batch_bytes=sum(c[0] for c in batch),
                count=len(batch), confirmation_token=token), batch


def reclaim_batch(root, batch, check):
    """Measure only confirmed reductions, excluding permanent deletion markers."""
    cleaned = freed = 0
    root = str(Path(root).resolve())
    for size, scope, sid, stamp in batch:
        if check:
            check()
        try:
            remaining = _erase_retired(root, scope, sid, expected_stamp=stamp)
            freed += max(0, size - remaining)
            cleaned += 1
        except (OSError, ValueError, sqlite3.Error, RuntimeError):
            # A verified terminal marker allows retry after partial archive cleanup.
            continue
    return dict(cleaned=cleaned, failed=len(batch) - cleaned, freed=freed)


def _run(root, tenant, user, binding, token, check):
    if not _slots.acquire(blocking=False):
        raise HTTPException(429, "正在统计空间，请稍后重试")
    try:
        report, batch = _report(root, tenant, user, binding, review_only=token is not None)
        if token is None:
            return report
        if not batch or token != report["confirmation_token"]:
            raise HTTPException(409, "已删除会话有变化，请刷新后重新确认")
        return reclaim_batch(root, batch, check)
    except (sqlite3.Error, OSError) as exc:
        raise HTTPException(503, "暂时无法读取存储信息") from exc
    finally:
        _slots.release()


async def storage(root, user, token=None, *, binding="", check=None):
    return await asyncio.to_thread(_run, root, user.tenant_id, user.user_id, binding, token, check)
