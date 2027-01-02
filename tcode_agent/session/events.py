"""Session Canonical Event Store、投影、重放与恢复工具。"""

from __future__ import annotations

import hashlib
import base64
import gzip
import io
import json
import os
import re
import threading
import time
import uuid
from collections import OrderedDict
from copy import deepcopy
from contextlib import contextmanager
from pathlib import Path
from typing import Any, BinaryIO, Callable, Iterator, Optional

from ..file_lock import lock_state_file as lock_file, state_thread_lock, unlock_file


SESSION_EVENT_SCHEMA_VERSION = 1
_LOCK = threading.RLock()
_FILE_LOCK_STATE = threading.local()
_OWNER_FIELDS = ("tenant_id", "user_id", "workspace_id")

# Private to writers under _LOCK. Never hand an event from this table to a
# caller. Limit both retained bytes and the number of active histories.
_WRITE_HEADS: OrderedDict[tuple[Path, str], tuple[bytes, list[dict[str, Any]]]] = OrderedDict()
# Shared budget for raw prefixes, including simultaneous desktop and web
# workers. Parsed records are evicted with their corresponding bytes.
_HEAD_BYTES = 4 * 1024 * 1024
_HEAD_LIMIT = 4


def _event_compact_bytes() -> int:
    try:
        return max(0, int(os.environ.get("TCODE_SESSION_EVENT_COMPACT_BYTES", "20971520")))
    except ValueError:
        return 20 * 1024 * 1024


def _event_archive_keep() -> int:
    try:
        return max(0, int(os.environ.get("TCODE_SESSION_EVENT_ARCHIVE_KEEP", "8")))
    except ValueError:
        return 8


class SessionEventIntegrityError(RuntimeError):
    """表示事件序列、摘要或 Owner 信息无法通过完整性检查。"""


def _hashed_lines(handle: BinaryIO, update: Callable[[bytes], None]) -> Iterator[str]:
    """Hash the exact JSONL bytes while retaining universal newline support."""
    for raw in handle:
        update(raw)
        if b"\r" in raw:
            for line in raw.splitlines(keepends=True):
                yield line.decode("utf-8")
        else:
            yield raw.decode("utf-8")


class SessionEventStore:
    """以每 Session 一个 JSONL 文件保存追加式权威事件。

    每条新事件都带单调 sequence、Owner、因果标识、幂等键和内容摘要。
    SQLite Session 行是查询投影；崩溃恢复可以从最近的 ``session.snapshot``
    事件重建，不需要调用模型或任何外部服务。
    """

    @classmethod
    def _base_dir(
        cls,
        workdir: Optional[str] = None,
        *,
        create: bool = True,
    ) -> Path:
        """返回事件根目录；只读探测可禁止创建已经删除的 Workspace。"""

        base = workdir or os.environ.get("TCODE_WORKDIR", os.getcwd())
        path = Path(base) / ".tcode" / "session_events"
        if create:
            path.mkdir(parents=True, exist_ok=True)
        return path

    @staticmethod
    def _safe_session_id(session_id: str) -> str:
        """把 Session ID 规范化为不会逃逸事件目录的文件名。"""

        normalized = str(session_id or "").strip() or "unknown-session"
        return re.sub(r"[^A-Za-z0-9_.-]+", "_", normalized)[:180]

    @classmethod
    def path_for(
        cls,
        session_id: str,
        workdir: Optional[str] = None,
        *,
        create: bool = True,
    ) -> Path:
        """返回指定 Session 的 Canonical Event Log 路径。"""

        return cls._base_dir(workdir, create=create) / (
            f"{cls._safe_session_id(session_id)}.jsonl"
        )

    @classmethod
    def _transaction_path(
        cls,
        session_id: str,
        workdir: Optional[str] = None,
    ) -> Path:
        return cls.path_for(session_id, workdir=workdir, create=False).with_suffix(".jsonl.txn")

    @classmethod
    @contextmanager
    def _process_lock(
        cls,
        session_id: str,
        *,
        workdir: Optional[str] = None,
        reading: bool = False,
    ):
        """跨进程串行化同一 Session；同线程嵌套调用复用同一把文件锁。"""

        from .preflight import sidecars
        path = cls.path_for(session_id, workdir=workdir, create=False)
        sidecars(path.absolute())
        lock_path = path.with_suffix(".jsonl.lock")
        if lock_path.is_symlink() or (lock_path.exists() and lock_path.stat().st_nlink != 1):
            raise SessionEventIntegrityError("unsafe_event_lock")
        if not reading and not lock_path.exists():
            from .preflight import check
            check(session_id, workdir)
        if reading and not lock_path.exists():
            yield
            sidecars(path.absolute())
            return
        if not reading and not path.parent.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
        key = str(lock_path)
        held = getattr(_FILE_LOCK_STATE, "held", None)
        if held is None:
            held = {}
            _FILE_LOCK_STATE.held = held
        existing = held.get(key)
        if existing is not None:
            existing[1] += 1
            try:
                yield
            finally:
                existing[1] -= 1
            return

        handle = lock_path.open("rb" if reading and os.name != "nt" else "a+b")
        acquired = False
        try:
            lock_file(handle)
            acquired = True
            held[key] = [handle, 1]
            sidecars(path.absolute())
            yield
        finally:
            held.pop(key, None)
            try:
                if acquired:
                    unlock_file(handle)
            finally:
                handle.close()

    @staticmethod
    def _fsync_directory(path: Path) -> None:
        """尽力把目录项刷盘；部分平台不支持时不影响主写入。"""

        try:
            descriptor = os.open(str(path), os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        except OSError:
            pass

    @classmethod
    def _append_transaction_bytes(cls, path: Path, payload: bytes) -> None:
        """追加一个完整批次。独立方法便于故障注入验证恢复能力。"""

        with path.open("ab") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())

    @classmethod
    def session_ids(cls, *, workdir: Optional[str] = None) -> list[str]:
        """列出事件根目录中拥有 Canonical Log 的安全 Session ID。"""

        return sorted(
            path.stem
            for path in cls._base_dir(workdir, create=False).glob("*.jsonl")
            if path.is_file()
        )

    @staticmethod
    def _json_bytes(value: Any) -> bytes:
        """按稳定键顺序编码 JSON，供摘要和落盘共同使用。"""

        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")

    @classmethod
    def _checksum(cls, event: dict[str, Any]) -> str:
        """计算不包含 checksum 字段的事件内容摘要。"""

        payload = {key: value for key, value in event.items() if key != "checksum"}
        return hashlib.sha256(cls._json_bytes(payload)).hexdigest()

    @staticmethod
    def _normalize_owner(
        owner: Optional[dict[str, Any]],
        metadata: Optional[dict[str, Any]],
    ) -> dict[str, str]:
        """从显式 Owner 或元数据中提取固定三元组。"""

        explicit = dict(owner or {})
        fallback = dict(metadata or {})
        return {
            field: str(explicit.get(field) or fallback.get(field) or "").strip()[:128]
            for field in _OWNER_FIELDS
        }

    @classmethod
    def _read_raw(
        cls,
        session_id: str,
        *,
        workdir: Optional[str] = None,
        update_digest: Optional[Callable[[bytes], None]] = None,
        _for_write: bool = False,
        _archive_matches: tuple[frozenset[str], list] | None = None,
        _append_keys: frozenset[str] | None = None,
    ) -> list[dict[str, Any]]:
        """读取可解析的原始事件，不在这里隐藏完整性错误。"""

        with state_thread_lock(_LOCK), cls._process_lock(session_id, workdir=workdir, reading=True):
            path = cls.path_for(session_id, workdir=workdir, create=False)
            key = (path.absolute(), str(session_id))
            if not path.exists():
                _WRITE_HEADS.pop(key, None)
                return []
            from . import preflight
            stamp = preflight._stamp(path)
            events: list[dict[str, Any]] = []
            raw = None
            source = None
            scan = None
            if _for_write and update_digest is None:
                prior = _WRITE_HEADS.pop(key, None)
                if stamp[2] <= _HEAD_BYTES and not (path.parent / "archive" / path.stem).exists():
                    raw = path.read_bytes()
                    offset = 0
                    # Only exact bytes, including the line boundary, prove
                    # that a previously verified transaction is unchanged.
                    if prior and raw.startswith(prior[0]):
                        offset = len(prior[0])
                        events = list(prior[1])
                    source = io.TextIOWrapper(io.BytesIO(raw[offset:]), encoding="utf-8")
                else:
                    # Oversized and archived journals stay out of _WRITE_HEADS.
                    # Stream the full log, checking the verified prefix in place.
                    scan = preflight._WriteScan(key[0], session_id, SESSION_EVENT_SCHEMA_VERSION)
                    update_digest = scan.update
            if source is None:
                source = path.open("rb") if update_digest is not None else path.open("r", encoding="utf-8")
            with source as handle:
                if scan and _append_keys is not None and _archive_matches is None:
                    events = scan.resume_transport(handle, _append_keys)
                prefix = len(events)
                lines = _hashed_lines(handle, update_digest) if update_digest is not None else handle
                for line_number, line in enumerate(lines, start=prefix + 1):
                    if not line.strip():
                        continue
                    try:
                        event = json.loads(line)
                    except Exception as exc:
                        raise SessionEventIntegrityError(
                            f"session event line {line_number} is not valid JSON"
                        ) from exc
                    if not isinstance(event, dict):
                        raise SessionEventIntegrityError(
                            f"session event line {line_number} is not an object"
                        )
                    events.append(event)
            if scan and prefix and not all(map(preflight._transport, events[prefix:])):
                # Never project mixed session state from a transport index.
                return cls._read_raw(session_id, workdir=workdir, _for_write=True)
            try:
                preflight._validate_history(session_id, events, workdir, scan.matched if scan else prefix,
                                            stamp, collect=_archive_matches, scan=scan)
            except (KeyError, ValueError, TypeError, AttributeError, OSError, EOFError) as exc:
                raise SessionEventIntegrityError("invalid_session_history") from exc
            if raw and raw.endswith(b"\n") and all(
                e.get("event_type") in ("session.snapshot", "session.patch", "turn.state", "model.call")
                for e in events
            ):
                _WRITE_HEADS[key] = (raw, events)
                while _WRITE_HEADS and (len(_WRITE_HEADS) > _HEAD_LIMIT or
                                        sum(len(row[0]) for row in _WRITE_HEADS.values()) > _HEAD_BYTES):
                    _WRITE_HEADS.popitem(last=False)
            return events

    @classmethod
    def append(
        cls,
        *,
        session_id: str,
        event_type: str,
        payload: Optional[dict[str, Any]] = None,
        metadata: Optional[dict[str, Any]] = None,
        owner: Optional[dict[str, Any]] = None,
        causation_id: str = "",
        idempotency_key: str = "",
        workdir: Optional[str] = None,
    ) -> dict[str, Any]:
        """幂等追加一条带完整性信息的 Session 事件。

        同一 Session 内重复的非空幂等键返回已有事件；Owner 一旦出现非空值，
        后续事件不得用不同值覆盖，从而避免跨租户日志拼接。
        """

        events = cls.append_batch(
            session_id=session_id,
            events=[
                {
                    "event_type": event_type,
                    "payload": payload,
                    "metadata": metadata,
                    "causation_id": causation_id,
                    "idempotency_key": idempotency_key,
                }
            ],
            owner=owner,
            workdir=workdir,
        )
        return events[0]

    @classmethod
    def append_batch(
        cls,
        *,
        session_id: str,
        events: list[dict[str, Any]],
        owner: Optional[dict[str, Any]] = None,
        workdir: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """整批追加事件。残留事务须在隔离副本核验，读取不补写或回滚。"""

        return cls._append_batch(session_id=session_id, events=events, owner=owner, workdir=workdir)

    @classmethod
    def _append_batch(
        cls,
        *,
        session_id: str,
        events: list[dict[str, Any]],
        owner: Optional[dict[str, Any]],
        workdir: Optional[str],
        locked_events: Optional[list[dict[str, Any]]] = None,
    ) -> list[dict[str, Any]]:
        normalized_session_id = str(session_id or "").strip()
        if not normalized_session_id:
            raise ValueError("session_id is required")
        specifications = [dict(item or {}) for item in list(events or [])]
        if not specifications:
            return []
        normalized_keys = [
            str(item.get("idempotency_key") or "").strip()[:240]
            for item in specifications
        ]
        with state_thread_lock(_LOCK), cls._process_lock(normalized_session_id, workdir=workdir):
            existing = locked_events if locked_events is not None else cls._read_raw(
                normalized_session_id, workdir=workdir, _for_write=True,
                _append_keys=frozenset(filter(None, normalized_keys)))
            existing_by_key = {
                str(item.get("idempotency_key") or ""): item
                for item in existing
                if str(item.get("idempotency_key") or "")
            }
            found = [key in existing_by_key for key in normalized_keys if key]
            if found and all(found) and len(found) == len(specifications):
                return [deepcopy(existing_by_key[key]) for key in normalized_keys]
            if any(found):
                raise SessionEventIntegrityError(
                    "session event transaction was only partially committed"
                )

            normalized_owner = cls._normalize_owner(
                owner,
                next(
                    (
                        item.get("metadata")
                        for item in specifications
                        if isinstance(item.get("metadata"), dict)
                    ),
                    None,
                ),
            )
            for existing_event in existing:
                event_owner = existing_event.get("owner")
                if not isinstance(event_owner, dict):
                    continue
                for field in _OWNER_FIELDS:
                    previous = str(event_owner.get(field) or "").strip()
                    current = normalized_owner[field]
                    if previous and current and previous != current:
                        raise SessionEventIntegrityError(
                            f"session event owner mismatch for {field}"
                        )

            transaction_id = f"txn-{uuid.uuid4()}"
            created_at = time.time()
            prepared: list[dict[str, Any]] = []
            for index, specification in enumerate(specifications, start=1):
                event = {
                    "schema_version": SESSION_EVENT_SCHEMA_VERSION,
                    "event_id": f"evt-{uuid.uuid4()}",
                    "session_id": normalized_session_id,
                    "sequence": len(existing) + index,
                    "transaction_id": transaction_id,
                    "transaction_index": index,
                    "transaction_size": len(specifications),
                    "event_type": str(specification.get("event_type") or "unknown").strip()
                    or "unknown",
                    "created_at": created_at,
                    "owner": normalized_owner,
                    "causation_id": str(specification.get("causation_id") or "").strip()[:240],
                    "idempotency_key": normalized_keys[index - 1],
                    "payload": dict(specification.get("payload") or {}),
                    "metadata": dict(specification.get("metadata") or {}),
                }
                event["checksum"] = cls._checksum(event)
                prepared.append(event)

            path = cls.path_for(normalized_session_id, workdir=workdir)
            batch = b"".join(cls._json_bytes(event) + b"\n" for event in prepared)
            current = path.read_bytes() if path.exists() else b""
            from . import preflight
            base = hashlib.sha256(current)
            key = (path.absolute(), normalized_session_id)
            head = _WRITE_HEADS.get(key)
            if ((head and head[1] is existing and head[0] != current)
                    or (existing and preflight.write_base_changed(key[0], base.digest()))):
                _WRITE_HEADS.pop(key, None)
                raise SessionEventIntegrityError("session_log_changed_before_append")
            if len(current) + len(batch) > _HEAD_BYTES or any(
                event["event_type"] == "session.deleted" for event in prepared
            ):
                _WRITE_HEADS.pop(key, None)
            transaction_path = cls._transaction_path(
                normalized_session_id,
                workdir=workdir,
            )
            journal = {
                "schema_version": 1,
                "session_id": normalized_session_id,
                "transaction_id": transaction_id,
                "base_size": len(current),
                "base_checksum": base.hexdigest(),
                "batch_checksum": hashlib.sha256(batch).hexdigest(),
                "batch_base64": base64.b64encode(batch).decode("ascii"),
            }
            temporary_path = transaction_path.with_name(
                f"{transaction_path.name}.tmp-{uuid.uuid4().hex}"
            )
            with temporary_path.open("wb") as handle:
                handle.write(cls._json_bytes(journal))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_path, transaction_path)
            cls._fsync_directory(transaction_path.parent)
            cls._append_transaction_bytes(path, batch)
            transaction_path.unlink(missing_ok=True)
            cls._fsync_directory(transaction_path.parent)
            if any(event["event_type"] == "session.deleted" for event in prepared):
                from .preflight import remember_retired
                remember_retired(path, existing + prepared)
            return prepared

    @classmethod
    def record_snapshot(
        cls,
        session_id: str,
        *,
        snapshot: dict[str, Any],
        owner: Optional[dict[str, Any]] = None,
        related_events: Optional[list[dict[str, Any]]] = None,
        workdir: Optional[str] = None,
    ) -> dict[str, Any]:
        """把完整 Session 状态压缩为首个 Snapshot 或最小尾部 Patch 事件。

        消息列表使用最长公共前缀，只记录发生变化位置之后的尾部；普通字段只
        记录变化键。这样 Event Log 仍可独立重放，同时避免每个 Turn 阶段重复
        保存整段历史消息。
        """

        with state_thread_lock(_LOCK), cls._process_lock(session_id, workdir=workdir):
            normalized_snapshot = dict(snapshot or {})
            digest = hashlib.sha256(cls._json_bytes(normalized_snapshot)).hexdigest()
            # The same thread and process locks cover the entire read/append.
            # Pending transactions require an offline decision before another write.
            existing = cls._read_raw(session_id, workdir=workdir, _for_write=True)
            projection = cls._project_events(session_id, existing)
            previous = projection.get("session")
            snapshot_event: Optional[dict[str, Any]] = None
            if projection.get("deleted"):
                # 删除是终态。迟到的 Worker 或旧进程不能通过保存快照复活
                # Session；related_events 仍可作为删除后的审计事件追加。
                snapshot_event = None
            elif not isinstance(previous, dict) or not previous:
                snapshot_event = {
                    "event_type": "session.snapshot",
                    "payload": {"session": normalized_snapshot},
                    "idempotency_key": f"snapshot:{digest}",
                }

            if snapshot_event is None and not projection.get("deleted"):
                sequences = ("messages", "display_messages")
                fields = {
                    key: value
                    for key, value in normalized_snapshot.items()
                    if key not in sequences and previous.get(key) != value
                }
                removed_fields = sorted(key for key in previous if key not in normalized_snapshot)
                payload: dict[str, Any] = {"fields": fields, "removed_fields": removed_fields}
                for key in sequences:
                    if key not in normalized_snapshot:
                        continue
                    old = previous.get(key) or []
                    new = normalized_snapshot.get(key) or []
                    if old == new and key in previous:
                        continue
                    start = 0
                    for a, b in zip(old, new):
                        if a != b:
                            break
                        start += 1
                    payload[f"{key}_from"] = start
                    payload[key] = new[start:]
                if fields or removed_fields or any(key in payload for key in sequences):
                    snapshot_event = {
                        "event_type": "session.patch",
                        "payload": payload,
                        "idempotency_key": f"snapshot:{digest}",
                    }

            batch = ([snapshot_event] if snapshot_event else []) + [
                dict(item or {}) for item in list(related_events or [])
            ]
            if batch:
                # Preserve the original chain once. Later compactions are patches
                # until enough new data accumulates to justify another archive.
                if (previous and not projection.get("deleted")
                        and not previous.get("compaction_count")
                        and int(normalized_snapshot.get("compaction_count") or 0) > 0):
                    cls.compact(session_id, snapshot=previous, owner=owner, workdir=workdir)
                    existing = cls._read_raw(session_id, workdir=workdir, _for_write=True)
                appended = cls._append_batch(
                    session_id=session_id,
                    events=batch,
                    owner=owner,
                    workdir=workdir,
                    locked_events=existing,
                )
                threshold = _event_compact_bytes()
                path = cls.path_for(session_id, workdir=workdir)
                size = path.stat().st_size if threshold and path.exists() else 0
                if threshold and size >= threshold and existing and existing[0].get("event_type") == "session.baseline":
                    # A large frozen transcript in the baseline cannot be made
                    # smaller by rotating it again on every progress update.
                    with path.open("rb") as stream:
                        size -= len(stream.readline())
                if threshold and size >= threshold:
                    cls.compact(
                        session_id,
                        snapshot=normalized_snapshot,
                        owner=owner,
                        workdir=workdir,
                    )
                return appended[0]
            return deepcopy(existing[-1]) if existing else {}

    @classmethod
    def list_by_type(cls, session_id: str, event_type: str | frozenset[str], *, workdir: Optional[str] = None) -> list[dict[str, Any]]:
        """Return matching history only after both hot and archived logs have passed validation."""
        matches = []
        kinds = frozenset([event_type]) if isinstance(event_type, str) else event_type
        events = cls._read_raw(session_id, workdir=workdir, _archive_matches=(kinds, matches))
        matches.extend(event for event in events if event.get("event_type") in kinds)
        return matches

    @classmethod
    def list(
        cls,
        session_id: str,
        *,
        workdir: Optional[str] = None,
        limit: Optional[int] = None,
        after_sequence: int = 0,
        verify: bool = True,
    ) -> list[dict[str, Any]]:
        """按 sequence 返回事件，并可执行摘要与连续性校验。"""

        events = cls._read_raw(session_id, workdir=workdir)
        filtered = [
            dict(event)
            for event in events
            if int(event.get("sequence", 0) or 0) > max(0, int(after_sequence))
        ]
        if limit is not None:
            return filtered[-max(0, int(limit)) :]
        return filtered

    @classmethod
    def verify(
        cls,
        events: list[dict[str, Any]],
        *,
        expected_session_id: str = "",
    ) -> None:
        """验证事件版本、Session、单调序列和 checksum。"""
        cls._verify_records(events, expected_session_id, 0)

    @classmethod
    def _verify_records(
        cls, events: list[dict[str, Any]], expected_session_id: Optional[str], prefix: int,
    ) -> None:
        # Even with a byte-identical prefix, check transaction groups across
        # the full history so a duplicate transaction spanning the cut fails.
        previous_sequence = prefix
        for event in (events[prefix:] if prefix else events):
            version = int(event.get("schema_version", 0) or 0)
            if version != SESSION_EVENT_SCHEMA_VERSION:
                raise SessionEventIntegrityError(f"unsupported session event schema: {version}")
            if expected_session_id and str(event.get("session_id") or "") != str(expected_session_id):
                raise SessionEventIntegrityError("session event id mismatch")
            sequence = int(event.get("sequence", 0) or 0)
            if sequence != previous_sequence + 1:
                raise SessionEventIntegrityError("session event sequence is not contiguous")
            checksum = str(event.get("checksum") or "")
            if not checksum or checksum != cls._checksum(event):
                raise SessionEventIntegrityError("session event checksum mismatch")
            previous_sequence = sequence

        transactions: set[str] = set()
        index = 0
        while index < len(events):
            event = events[index]
            transaction_id = str(event.get("transaction_id") or "")
            if not transaction_id:
                index += 1
                continue
            if transaction_id in transactions:
                raise SessionEventIntegrityError("duplicate session transaction")
            transactions.add(transaction_id)
            try:
                transaction_size = int(event.get("transaction_size", 0) or 0)
            except Exception as exc:
                raise SessionEventIntegrityError("invalid session event transaction size") from exc
            if transaction_size < 1 or index + transaction_size > len(events):
                raise SessionEventIntegrityError("session event transaction is incomplete")
            group = events[index : index + transaction_size]
            if any(str(item.get("transaction_id") or "") != transaction_id for item in group):
                raise SessionEventIntegrityError("session event transaction is not contiguous")
            if [int(item.get("transaction_index", 0) or 0) for item in group] != list(
                range(1, transaction_size + 1)
            ):
                raise SessionEventIntegrityError("session event transaction indexes are invalid")
            if any(int(item.get("transaction_size", 0) or 0) != transaction_size for item in group):
                raise SessionEventIntegrityError("session event transaction sizes do not match")
            index += transaction_size

    @classmethod
    def project_for_startup(
        cls, session_id: str, verified_deletions: dict[str, str],
    ) -> dict[str, Any]:
        """Only for logs missing from SQLite. Reuse a verified deletion, never live state."""
        with state_thread_lock(_LOCK), cls._process_lock(session_id, reading=True):
            path = cls.path_for(session_id, create=False)
            if not path.exists():
                return {}
            # Bind the proof to the expected ID, verifier version and every byte.
            # Bump the prefix if verification or tombstone semantics change.
            prefix = f"deleted-v1:{SESSION_EVENT_SCHEMA_VERSION}:{session_id}\0".encode()
            previous = verified_deletions.get(session_id)
            if previous and not (path.parent / "archive" / path.stem).exists():
                with path.open("rb") as handle:
                    digest = hashlib.file_digest(handle, lambda: hashlib.sha256(prefix))
                if previous == digest.hexdigest():
                    return {"deleted": True}

            # First startup: hash while reading, never scan the log twice just
            # to populate the cache. Changed files also take this verified path.
            digest = hashlib.sha256(prefix)
            events = cls._read_raw(session_id, update_digest=digest.update)
            projection = cls._project_events(session_id, events)
            if projection.get("deleted"):
                verified_deletions[session_id] = digest.hexdigest()
            return projection

    @classmethod
    def project(
        cls,
        session_id: str,
        *,
        workdir: Optional[str] = None,
    ) -> dict[str, Any]:
        """从事件重放出最新 Session Snapshot 和 Turn 状态。"""

        return cls._project_events(session_id, cls.list(session_id, workdir=workdir))

    @staticmethod
    def apply_session_patch(snapshot: Optional[dict[str, Any]], payload: dict[str, Any]) -> dict[str, Any]:
        """Replay both legacy full fields and the two independent message tails."""
        current = dict(snapshot or {})
        for key in list(payload.get("removed_fields") or []):
            current.pop(str(key), None)
        if isinstance(payload.get("fields"), dict):
            current.update(dict(payload["fields"]))
        for key in ("messages", "display_messages"):
            if f"{key}_from" in payload and isinstance(payload.get(key), list):
                start = max(0, int(payload.get(f"{key}_from") or 0))
                current[key] = [*list(current.get(key) or [])[:start], *payload[key]]
        return current

    @staticmethod
    def _project_events(session_id: str, events: list[dict[str, Any]]) -> dict[str, Any]:
        projection: dict[str, Any] = {
            "session_id": str(session_id or ""),
            "session": {},
            "deleted": False,
            "active_turn": {},
            "last_turn": {},
            "last_sequence": 0,
        }
        for event in events:
            payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
            event_type = str(event.get("event_type") or "")
            projection["last_sequence"] = int(event.get("sequence", 0) or 0)
            if event_type == "session.deleted":
                projection["session"] = {}
                projection["deleted"] = True
                projection["active_turn"] = {}
            elif event_type == "session.baseline" and isinstance(
                payload.get("projection"), dict
            ):
                baseline = dict(payload["projection"])
                projection.update(baseline)
                projection["session_id"] = str(session_id or "")
                projection["last_sequence"] = int(event.get("sequence", 0) or 0)
            elif projection["deleted"]:
                # Tombstone 是永久终态；兼容历史上删除后又被迟到写入的
                # snapshot/patch/turn 事件，但绝不让它们恢复查询投影。
                continue
            elif event_type == "session.snapshot" and isinstance(payload.get("session"), dict):
                projection["session"] = dict(payload["session"])
            elif event_type == "session.patch":
                projection["session"] = SessionEventStore.apply_session_patch(projection.get("session"), payload)
            elif event_type == "turn.state":
                if bool((event.get("metadata") or {}).get("terminal")):
                    projection["last_turn"] = dict(payload)
                    projection["active_turn"] = {}
                else:
                    projection["active_turn"] = dict(payload)
            elif event_type.startswith("runtime.v2.") and isinstance(
                payload.get("event"), dict
            ):
                from ..protocol.v2.persistence import apply_runtime_event_projection

                projection["runtime_v2"] = apply_runtime_event_projection(
                    dict(projection.get("runtime_v2") or {}),
                    dict(payload["event"]),
                )
            elif event_type == "session.compacted":
                projection["last_compaction"] = dict(payload)
        return projection

    @classmethod
    def compact(
        cls,
        session_id: str,
        *,
        snapshot: dict[str, Any],
        owner: Optional[dict[str, Any]] = None,
        workdir: Optional[str] = None,
    ) -> dict[str, Any]:
        """Archive the full audit log and replace the hot log with one baseline."""

        normalized_session_id = str(session_id or "").strip()
        with state_thread_lock(_LOCK), cls._process_lock(normalized_session_id, workdir=workdir):
            events = cls._read_raw(normalized_session_id, workdir=workdir)
            if not events:
                return {}
            cls.verify(events, expected_session_id=normalized_session_id)
            projection = cls.project(normalized_session_id, workdir=workdir)
            projection["session"] = dict(snapshot or projection.get("session") or {})
            covered_sequence = int(events[-1].get("sequence", 0) or 0)
            normalized_owner = cls._normalize_owner(owner, events[-1].get("metadata"))
            if not any(normalized_owner.values()):
                normalized_owner = cls._normalize_owner(events[-1].get("owner"), None)

            path = cls.path_for(normalized_session_id, workdir=workdir)
            original = path.read_bytes()
            archive_dir = cls._base_dir(workdir) / "archive" / cls._safe_session_id(
                normalized_session_id
            )
            archive_dir.mkdir(parents=True, exist_ok=True)
            archive_path = archive_dir / (
                f"{int(time.time() * 1000)}-seq-{covered_sequence}.jsonl.gz"
            )
            archive_temp = archive_path.with_suffix(".gz.tmp")
            archive_temp.write_bytes(gzip.compress(original, compresslevel=6))
            with archive_temp.open("rb") as handle:
                os.fsync(handle.fileno())
            os.replace(archive_temp, archive_path)
            cls._fsync_directory(archive_dir)
            from .event_archive import EventArchiveStore

            # 索引失败时不替换热日志，确保每份冷归档都可发现、可回读。
            EventArchiveStore.index(archive_path, workdir=workdir)

            transaction_id = f"txn-{uuid.uuid4()}"
            baseline = {
                "schema_version": SESSION_EVENT_SCHEMA_VERSION,
                "event_id": f"evt-{uuid.uuid4()}",
                "session_id": normalized_session_id,
                "sequence": 1,
                "transaction_id": transaction_id,
                "transaction_index": 1,
                "transaction_size": 1,
                "event_type": "session.baseline",
                "created_at": time.time(),
                "owner": normalized_owner,
                "causation_id": "",
                "idempotency_key": f"baseline:{covered_sequence}:{hashlib.sha256(original).hexdigest()}",
                "payload": {
                    "covered_sequence": covered_sequence,
                    "archive": archive_path.relative_to(cls._base_dir(workdir)).as_posix(),
                    "projection": projection,
                },
                "metadata": {"physical_compaction": True},
            }
            baseline["checksum"] = cls._checksum(baseline)
            replacement = cls._json_bytes(baseline) + b"\n"
            temporary = path.with_suffix(f".jsonl.{uuid.uuid4().hex}.tmp")
            with temporary.open("wb") as handle:
                handle.write(replacement)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
            _WRITE_HEADS.pop((path.absolute(), normalized_session_id), None)
            cls._fsync_directory(path.parent)

            keep = _event_archive_keep()
            archives = sorted(archive_dir.glob("*.jsonl.gz"), key=lambda item: item.stat().st_mtime)
            if keep > 0:
                for stale in archives[:-keep]:
                    EventArchiveStore.remove(stale, workdir=workdir)
                    stale.unlink(missing_ok=True)
            return baseline


def session_event_contract_document() -> dict[str, Any]:
    """返回第三批 Session Event 单轨合同说明。"""

    return {
        "schema_version": SESSION_EVENT_SCHEMA_VERSION,
        "contract_id": "tcode.session-events.v1",
        "canonical_source": "append-only-session-event-log",
        "projection_store": "sqlite",
        "owner_fields": list(_OWNER_FIELDS),
        "sequence": "strictly-monotonic-per-session",
        "atomic_batches": True,
        "crash_recovery": "write-ahead-transaction-journal",
        "cross_process_locking": True,
        "idempotency": True,
        "checksum": "sha256",
        "replay_external_side_effects": False,
        "compaction_preserves_audit_chain": True,
        "delete_semantics": "owner-checked-tombstone-prevents-resurrection",
        "runtime_v2_event_prefix": "runtime.v2.",
        "runtime_v2_high_frequency_deltas_persisted": False,
    }


__all__ = [
    "SESSION_EVENT_SCHEMA_VERSION",
    "SessionEventIntegrityError",
    "SessionEventStore",
    "session_event_contract_document",
]
