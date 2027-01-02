"""Host-owned semantic-memory capability used by plugins and lifecycle code.

The service is the only plugin-facing path to the existing global, team, worker,
and session stores.  It keeps filesystem paths private, emits typed lifecycle
hooks, and returns JSON-compatible projections without embeddings.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import uuid
from contextvars import ContextVar
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any, Mapping, Optional

from ..atomic_storage import atomic_write_json, file_transaction
from ..plugins.hooks import HookDispatchMode, HookEvent, HookRegistry
from ..runtime.workspace_registry import plugin_workspace, registry_workspace
from . import lineage, usage
from ..team.memory import TeamMemoryManager
from ..team.worker_memory import WorkerMemoryManager
from .indexing import store_version
from .manager import MemoryManager
from .retention import publication_guard
from .session_memory import SessionMemoryManager
from .vector_store import FaissVectorStore


_dispatching = ContextVar("memory_hook_stack", default=())

MEMORY_SCOPES = frozenset({"global", "team", "worker", "session"})


async def _storage_call(function, *args, **kwargs):
    """Wait off the event loop, including for any in-flight commit on cancellation."""
    task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # A caller must never see cancellation and later discover a detached write.
        await task
        raise


class MemoryServiceError(RuntimeError):
    """Base failure raised by the host memory capability."""

    code = "memory.service"


class MemoryOperationRejected(MemoryServiceError):
    """A before hook explicitly rejected a memory operation."""

    code = "memory.operation.rejected"


class MemoryConflict(MemoryOperationRejected):
    """A host-authored clarification which is safe to show to the user."""


def memory_target(scope: str, scope_key: str = "") -> str:
    """Return the canonical permission target for one memory namespace."""

    normalized_scope = str(scope or "").strip().lower()
    normalized_key = str(scope_key or "").strip()
    if normalized_scope not in MEMORY_SCOPES:
        raise ValueError(f"unsupported memory scope: {scope!r}")
    if normalized_scope == "global":
        if normalized_key:
            raise ValueError("global memory does not accept a scope_key")
        return "global"
    if not normalized_key:
        raise ValueError(f"{normalized_scope} memory requires a scope_key")
    if (
        len(normalized_key) > 240
        or normalized_key in {".", ".."}
        or any(token in normalized_key for token in ("/", "\\", "\x00"))
    ):
        raise ValueError("memory scope_key must be an opaque identifier, not a path")
    return f"{normalized_scope}:{normalized_key}"


def _entry_dict(entry: Any) -> dict[str, Any]:
    if is_dataclass(entry):
        raw = asdict(entry)
    elif isinstance(entry, Mapping):
        raw = dict(entry)
    else:
        raw = dict(vars(entry))
    raw.pop("embedding", None)
    raw.pop("search_text", None)
    raw.pop("idempotency_digests", None)
    if is_dataclass(entry):
        raw.update(usage.public_fields(entry))
    return raw


class ScopedMemoryService:
    """Versioned, hook-aware adapter over the existing scoped memory stores."""

    def __init__(self, workdir: str) -> None:
        resolved = Path(lineage.root(workdir)).expanduser().resolve()
        self.workdir = str(resolved)

    @staticmethod
    def _normalize_scope(scope: str, scope_key: str = "") -> tuple[str, str]:
        target = memory_target(scope, scope_key)
        normalized_scope, _, normalized_key = target.partition(":")
        return normalized_scope, normalized_key

    @staticmethod
    def _manager(scope: str):
        return {
            "global": MemoryManager,
            "team": TeamMemoryManager,
            "worker": WorkerMemoryManager,
            "session": SessionMemoryManager,
        }[scope]

    async def _dispatch(self, event, **kwargs):
        # A public observer may call ctx.memory.query to inspect a write.
        # Do not recursively notify the same observer or bypass a before hook.
        stack = _dispatching.get()
        if event in stack:
            if event.value.endswith(".before"):
                raise MemoryOperationRejected("recursive memory before hook")
            return {}
        token = _dispatching.set((*stack, event))
        try:
            # Direct callers can arrive without a registry binding. Prefer the
            # service's own workspace, never another workspace's registrations.
            unbound = not plugin_workspace.get()
            with registry_workspace(self.workdir):
                if not unbound or HookRegistry.list_hooks(event.value):
                    return await HookRegistry.dispatch(event, **kwargs)
            return await HookRegistry.dispatch(event, **kwargs)
        finally:
            _dispatching.reset(token)

    async def _before(
        self,
        event: HookEvent,
        *,
        operation_id: str,
        scope: str,
        scope_key: str,
        request: dict[str, Any],
        extra: Optional[dict[str, Any]] = None,
        allow_rejection: bool = True,
    ) -> dict[str, Any]:
        payload = {
            "operation_id": operation_id,
            "scope": scope,
            "scope_key": scope_key,
            "__workspace_path": self.workdir,
            **dict(extra or {}),
        }
        output = await self._dispatch(
            event,
            input_data=payload,
            output_data={"action": "continue", "request": dict(request)},
            mode=HookDispatchMode.SERIAL,
        )
        if (
            allow_rejection
            and str(output.get("action") or "continue").strip().lower() == "deny"
        ):
            reason = str(output.get("reason") or "memory operation rejected by plugin")
            raise MemoryOperationRejected(reason[:500])
        patched = output.get("request")
        if not isinstance(patched, Mapping):
            raise MemoryServiceError("memory before hook returned an invalid request patch")
        return dict(patched)

    async def _after(self, event: HookEvent, payload: dict[str, Any]) -> None:
        payload = {"__workspace_path": self.workdir, **payload}
        await self._dispatch(
            event,
            input_data=payload,
            mode=HookDispatchMode.PARALLEL,
        )

    async def _error(
        self,
        *,
        operation: str,
        operation_id: str,
        scope: str,
        scope_key: str,
        error: BaseException,
    ) -> None:
        try:
            await self._dispatch(
                HookEvent.MEMORY_OPERATION_ERROR,
                input_data={
                    "operation_id": operation_id,
                    "operation": operation,
                    "scope": scope,
                    "scope_key": scope_key,
                    "__workspace_path": self.workdir,
                    "error_type": type(error).__name__,
                    "error": str(error)[:500],
                },
                mode=HookDispatchMode.PARALLEL,
            )
        except Exception:
            pass

    def _load_raw(self, scope: str, scope_key: str) -> list[Any]:
        manager = self._manager(scope)
        if scope == "global":
            return list(manager.load(self.workdir))
        return list(manager.load(scope_key, self.workdir))

    def _query_raw(
        self,
        scope: str,
        scope_key: str,
        *,
        query: Optional[str],
        limit: int,
        level: str,
        filters: Optional[dict[str, Any]],
        related: bool,
        task_type: str,
        defer_hits: bool,
    ) -> list[Any]:
        manager = self._manager(scope)
        args = () if scope == "global" else (scope_key,)
        options = dict(workdir=self.workdir, query=query, limit=limit, level=level, filters=filters)
        if defer_hits:
            if scope != "team" or not related:
                raise ValueError("Only team drill-down can defer hit tracking")
            options["defer_hits"] = True
        if related:
            return manager.query_related(*args, task_type=task_type, **options)
        return manager.query(*args, **options)

    def _get_raw(self, scope: str, scope_key: str, memory_id: str) -> Any:
        if lineage.desktop_scope.managed() and not self._scope_path(scope, scope_key).is_file():
            return None
        return next((item for item in self._load_raw(scope, scope_key) if item.id == memory_id), None)

    def _put_raw(
        self,
        scope: str,
        scope_key: str,
        *,
        content: str,
        tags: list[str],
        source: str,
        structured: Optional[dict[str, Any]],
        transfer=None,
        idempotency_digest: str = "",
        expires_at: str = "",
        edit=None,
        explicit=False,
    ) -> Any:
        manager = self._manager(scope)
        args = () if scope == "global" else (scope_key,)
        return manager._publish(
            *args, workdir=self.workdir,
            content=content,
            tags=tags,
            source=source,
            structured=structured, _transfer=transfer, _idempotency_digest=idempotency_digest,
            expires_at=expires_at, _edit=edit,
            **({"_explicit": True} if explicit else {}),
        )

    def _delete_raw(self, scope: str, scope_key: str, memory_id: str) -> bool:
        manager = self._manager(scope)
        if scope == "global":
            return bool(manager.delete(memory_id, workdir=self.workdir))
        return bool(manager.delete(scope_key, self.workdir, memory_id))

    async def query(
        self,
        *,
        scope: str,
        scope_key: str = "",
        query: Optional[str] = None,
        limit: int = 20,
        level: str = "l1",
        filters: Optional[dict[str, Any]] = None,
        source: str = "host",
    ) -> dict[str, Any]:
        receipt, items = await self._recall(
            scope=scope, scope_key=scope_key, query=query, limit=limit, level=level,
            filters=filters, source=source,
        )
        return {**receipt, "items": [_entry_dict(item) for item in items]}

    async def query_entries(self, **kwargs):
        """Internal typed projection, using the same hooks as the plugin API."""
        _, items = await self._recall(**kwargs)
        return items

    def finalize_team_recall(self, team_id, selected):
        if not selected or selected[0].score is None:
            return selected
        scope, key = self._normalize_scope("team", team_id)
        return usage.record_hits(self._manager(scope), self._scope_path(scope, key), self.workdir, selected)

    async def _recall(self, *, scope, scope_key="", query=None, limit=20, level="l1",
                      filters=None, source="host", related=False, task_type="", defer_hits=False,
                      require_query=False):
        scope, scope_key = self._normalize_scope(scope, scope_key)
        operation_id = uuid.uuid4().hex
        try:
            request = await self._before(
                HookEvent.MEMORY_RECALL_BEFORE,
                operation_id=operation_id,
                scope=scope,
                scope_key=scope_key,
                request={
                    "query": str(query or "")[:4000],
                    "limit": max(1, min(int(limit or 20), 200)),
                    "level": str(level or "l1").lower(),
                    "filters": dict(filters or {}),
                },
                extra={"source": source},
            )
            safe_limit = max(1, min(int(request.get("limit") or 20), 200))
            safe_level = str(request.get("level") or "l1").lower()
            if safe_level not in {"l0", "l1", "l2"}:
                safe_level = "l1"
            safe_filters = request.get("filters")
            if safe_filters is not None and not isinstance(safe_filters, Mapping):
                raise ValueError("memory filters must be an object")
            query_text = str(request.get("query") or "").strip()[:4000]
            items = [] if require_query and not query_text else await _storage_call(
                self._query_raw, scope,
                scope_key,
                query=query_text or None,
                limit=safe_limit,
                level=safe_level,
                filters=dict(safe_filters or {}),
                related=related,
                task_type=task_type,
                defer_hits=defer_hits,
            )
            result = {
                "operation_id": operation_id,
                "scope": scope,
                "scope_key": scope_key,
            }
            await self._after(
                HookEvent.MEMORY_RECALL_AFTER,
                {
                    "operation_id": operation_id,
                    "scope": scope,
                    "scope_key": scope_key,
                    "source": source,
                    "count": len(items),
                    "memory_ids": [str(getattr(item, "id", "")) for item in items],
                    "scores": [getattr(item, "score", None) for item in items],
                },
            )
            return result, items
        except BaseException as exc:
            await self._error(
                operation="recall",
                operation_id=operation_id,
                scope=scope,
                scope_key=scope_key,
                error=exc,
            )
            raise

    async def put(
        self,
        *,
        scope: str,
        scope_key: str = "",
        content: str,
        tags: Optional[list[str]] = None,
        structured: Optional[dict[str, Any]] = None,
        source: str = "host",
        idempotency_key: str = "",
        expires_at: str = "",
    ) -> dict[str, Any]:
        return await self._write(scope=scope, scope_key=scope_key, content=content, tags=tags,
                                 structured=structured, source=source, idempotency_key=idempotency_key,
                                 expires_at=expires_at)

    async def update(
        self, *, scope: str, scope_key: str = "", memory_id: str, expected_revision: str, content: str,
        tags: Optional[list[str]] = None, structured: Optional[dict[str, Any]] = None,
        expires_at: Optional[str] = None, source: str = "host",
    ) -> dict[str, Any]:
        """Replace content and structured fields, keeping omitted tags and expiry."""
        if not memory_id or not expected_revision:
            raise ValueError("memory_id and expected_revision are required")
        return await self._write(scope=scope, scope_key=scope_key, content=content, tags=tags,
                                 structured=structured, source=source, idempotency_key="",
                                 expires_at=expires_at, memory_id=memory_id, expected_revision=expected_revision)

    async def save_explicit(self, request, *, source: str):
        """Resolve a verbatim user request in the project scope after tool admission."""
        from .conventions import RecalledRule, conflict_message, convention, plain_entry

        rule = convention(request.body)
        filters = {"convention_key": rule.key} if rule else {"content": request.body}
        candidates = await self.query_entries(scope="global", filters=filters, source=source, limit=5)
        if len(candidates) > 1 or (
            candidates and not request.correct and candidates[0]._memory_body != request.body
        ):
            choices = [RecalledRule(parsed, "global", entry.source, entry.id) for entry in candidates
                       if (parsed := convention(entry._memory_body))]
            if len({item.rule.value for item in choices}) > 1:
                raise MemoryConflict(conflict_message(choices))
            raise MemoryConflict("已有同一项约定。请明确要更正的记录，或说明新规则适用的范围。")
        original = candidates[0] if candidates else None
        if original and (original.expires_at or lineage.is_linked(original) or not plain_entry(original)):
            raise MemoryConflict("已有记录带有适用条件、来源关联或保留期限。请先确认原记录，未改动。")
        if original and request.correct:
            previous = convention(original._memory_body)
            if request.previous_value and (not previous or previous.value != request.previous_value):
                raise MemoryConflict("给出的原值与现有项目记忆不一致。请核对原值后再更正。")
            if previous and previous.tail and (not rule or previous.tail != rule.tail):
                raise MemoryConflict("原记录含有其他条件。请确认更正后的完整规则及适用范围。")
        if original and original._memory_body == request.body:
            return {"entry": {**_entry_dict(original), "content": request.body}, "created": False}
        if request.correct and not original:
            raise MemoryConflict("没有找到唯一可更正的原记录。请指定原约定或记录 ID。")
        return await self._write(
            scope="global", scope_key="", content=request.body, source=source, explicit=True,
            memory_id=original.id if original else "", expected_revision=original.revision if original else "",
            tags=None, structured=None, idempotency_key="", expires_at=None,
        )

    async def verify_explicit(self, request, saved, *, source: str) -> bool:
        """Check the visible receipt, then reject races, including changes from after hooks."""
        from .conventions import convention, matches

        records = await self.query_entries(
            scope="global", source=source, filters={"id": saved["id"]}, limit=1,
        )
        if (len(records) != 1 or records[0].id != saved["id"] or not saved["revision"]
                or records[0].revision != saved["revision"] or records[0]._memory_body != request.body):
            return False

        def current():
            if not self._scope_path("global", "").is_file():
                return False
            rule = convention(request.body)
            # This check can only veto. Never return rows hidden by a hook.
            rows = [item for item in self._load_raw("global", "") if matches(item, rule, request.body)]
            return (len(rows) == 1 and rows[0].id == saved["id"] and rows[0].content == request.body
                    and lineage.revision(rows[0]) == saved["revision"])

        return await _storage_call(current)

    async def still_current(self, records) -> bool:
        """A slow generation may cross a correction, deletion, expiry or new conflict.

        Only veto a stale projection. The provider and the user never receive any
        record, identifier or value not admitted by the original recall.
        """
        from .conventions import convention

        def check():
            for scope, key in {(r.scope, r.scope_key) for r in records}:
                if not self._scope_path(scope, key).is_file():
                    return False
                rows = self._load_raw(scope, key)
                current = {item.id: lineage.revision(item) for item in rows}
                expected = [r for r in records if (r.scope, r.scope_key) == (scope, key)]
                if any(current.get(r.memory_id) != r.revision for r in expected):
                    return False
                values = {(r.rule.value, r.rule.tail) for r in records}
                for item in rows:
                    rule = convention(item.content)
                    if (rule and rule.key == expected[0].rule.key
                            and (rule.value, rule.tail) not in values):
                        return False
            return True

        return await _storage_call(check)

    async def _write(
        self, *, scope, scope_key, content, tags, structured, source, idempotency_key,
        expires_at, memory_id="", expected_revision="", explicit=False,
    ) -> dict[str, Any]:
        scope, scope_key = self._normalize_scope(scope, scope_key)
        operation_id = uuid.uuid4().hex
        action = "update" if memory_id else "put"
        try:
            request = await self._before(
                HookEvent.MEMORY_WRITE_BEFORE,
                operation_id=operation_id,
                scope=scope,
                scope_key=scope_key,
                request={
                    "content": str(content or "").strip(),
                    "tags": None if memory_id and tags is None else [
                        str(item).strip() for item in (tags or []) if str(item).strip()
                    ],
                    "structured": dict(structured or {}),
                    "idempotency_key": str(idempotency_key or "").strip(),
                    "expires_at": expires_at,
                },
                extra={"source": source, "action": action, "memory_id": memory_id,
                       "expected_revision": expected_revision},
            )
            safe_content = str(request.get("content") or "").strip()
            if not safe_content:
                raise ValueError("Memory content cannot be empty")
            safe_tags = request.get("tags") or []
            if not isinstance(safe_tags, (list, tuple)):
                raise ValueError("memory tags must be an array")
            normalized_tags = [
                str(item).strip()[:200]
                for item in safe_tags
                if str(item).strip() and not str(item).strip().startswith("tcode:idempotency:")
            ][:64]
            key = str(request.get("idempotency_key") or "").strip()
            structured_value = request.get("structured")
            if structured_value is not None and not isinstance(structured_value, Mapping):
                raise ValueError("structured memory fields must be an object")
            if len(key) > 500:
                raise ValueError("idempotency_key must be at most 500 characters")
            if explicit and (safe_content != content or structured_value or key or request.get("expires_at")):
                raise MemoryOperationRejected("写入前规则被改动，已停止保存。")
            edit = None
            if memory_id:
                if key:
                    raise ValueError("Cannot change idempotency_key during update")
                edit = {"id": memory_id, "expected_revision": expected_revision,
                        "keep_tags": request.get("tags") is None,
                        "keep_expiry": request.get("expires_at") is None}
            entry, created = await _storage_call(
                self._put_raw, scope, scope_key, content=safe_content, tags=normalized_tags,
                source=str(source or "host")[:200], structured=dict(structured_value or {}),
                idempotency_digest=hashlib.sha256(key.encode()).hexdigest() if key else "",
                expires_at=request.get("expires_at"), edit=edit,
                **({"explicit": True} if explicit else {}),
            )
            result = {
                "operation_id": operation_id,
                "scope": scope,
                "scope_key": scope_key,
                "created": created,
                "entry": _entry_dict(entry),
            }
            await self._after(
                HookEvent.MEMORY_WRITE_AFTER,
                {
                    "operation_id": operation_id,
                    "scope": scope,
                    "scope_key": scope_key,
                    "source": source,
                    "created": created,
                    "action": action,
                    "revision": lineage.revision(entry),
                    "previous_revision": entry.previous_revision,
                    "memory_id": str(getattr(entry, "id", "")),
                },
            )
            return result
        except BaseException as exc:
            await self._error(
                operation="update" if memory_id else "write",
                operation_id=operation_id,
                scope=scope,
                scope_key=scope_key,
                error=exc,
            )
            raise

    async def feedback(
        self, *, scope: str, scope_key: str = "", memory_id: str, expected_revision: str,
        helpful: bool, source: str = "host",
    ) -> dict[str, Any]:
        scope, scope_key = self._normalize_scope(scope, scope_key)
        operation_id = uuid.uuid4().hex
        try:
            if not memory_id or not expected_revision or type(helpful) is not bool:
                raise ValueError("memory_id, expected_revision and boolean helpful are required")
            await self._before(
                HookEvent.MEMORY_WRITE_BEFORE, operation_id=operation_id, scope=scope, scope_key=scope_key,
                request={"helpful": helpful}, extra={"source": source, "action": "feedback",
                    "memory_id": memory_id, "expected_revision": expected_revision},
            )
            stats = await _storage_call(
                usage.feedback, self._manager(scope), self._scope_path(scope, scope_key),
                self.workdir, memory_id, expected_revision, helpful,
            )
            result = {"operation_id": operation_id, "scope": scope, "scope_key": scope_key,
                      "memory_id": memory_id, "helpful": helpful, **stats}
            await self._after(HookEvent.MEMORY_WRITE_AFTER,
                              {**result, "action": "feedback", "source": source, "created": False})
            return result
        except BaseException as exc:
            await self._error(operation="feedback", operation_id=operation_id, scope=scope,
                              scope_key=scope_key, error=exc)
            raise

    async def delete(
        self,
        *,
        scope: str,
        scope_key: str = "",
        memory_id: str,
        source: str = "host",
    ) -> dict[str, Any]:
        scope, scope_key = self._normalize_scope(scope, scope_key)
        operation_id = uuid.uuid4().hex
        normalized_id = str(memory_id or "").strip()
        if not normalized_id:
            raise ValueError("memory_id is required")
        try:
            request = await self._before(
                HookEvent.MEMORY_DELETE_BEFORE,
                operation_id=operation_id,
                scope=scope,
                scope_key=scope_key,
                request={"memory_id": normalized_id},
                extra={"source": source, "cleanup_scope": False},
            )
            normalized_id = str(request.get("memory_id") or "").strip()
            if not normalized_id:
                raise ValueError("memory_id is required")
            deleted = await _storage_call(self._delete_raw, scope, scope_key, normalized_id)
            result = {
                "operation_id": operation_id,
                "scope": scope,
                "scope_key": scope_key,
                "memory_id": normalized_id,
                "deleted": deleted,
            }
            await self._after(
                HookEvent.MEMORY_DELETE_AFTER,
                {**result, "source": source, "cleanup_scope": False},
            )
            return result
        except BaseException as exc:
            await self._error(
                operation="delete",
                operation_id=operation_id,
                scope=scope,
                scope_key=scope_key,
                error=exc,
            )
            raise

    async def promote(
        self,
        *,
        source_scope: str,
        source_scope_key: str = "",
        memory_id: str,
        target_scope: str,
        target_scope_key: str = "",
        move: bool = False,
        independent: bool = False,
        operation_id: str = "",
        source: str = "host",
    ) -> dict[str, Any]:
        source_scope, source_scope_key = self._normalize_scope(
            source_scope, source_scope_key
        )
        target_scope, target_scope_key = self._normalize_scope(
            target_scope, target_scope_key
        )
        operation_id = operation_id or uuid.uuid4().hex
        try:
            request = await self._before(
                HookEvent.MEMORY_PROMOTE_BEFORE,
                operation_id=operation_id,
                scope=source_scope,
                scope_key=source_scope_key,
                request={"memory_id": str(memory_id or "").strip(), "move": bool(move)},
                extra={
                    "source": source,
                    "target_scope": target_scope,
                    "target_scope_key": target_scope_key,
                    "independent": independent,
                },
            )
            normalized_id = str(request.get("memory_id") or "").strip()
            moved = bool(request.get("move"))
            if moved and not move:
                raise MemoryServiceError("a copy cannot be changed into a move")
            if not isinstance(independent, bool):
                raise ValueError("independent must be a boolean")
            if not isinstance(operation_id, str) or not operation_id.strip() or len(operation_id) > 128:
                raise ValueError("operation_id must be a nonempty string of at most 128 characters")
            if (source_scope, source_scope_key) == (target_scope, target_scope_key):
                raise ValueError("source and target must be different memory scopes")

            def publish(entry, transfer=None):
                entry_data = lineage.source_body(self.workdir, entry, self._scope_path(source_scope, source_scope_key))
                return self._put_raw(
                    target_scope,
                    target_scope_key,
                    transfer=transfer,
                    content=str(entry_data.get("content") or ""),
                    expires_at=entry_data.get("expires_at", ""),
                    tags=[
                        *[str(item) for item in entry_data.get("tags", [])
                          if not str(item).startswith("tcode:idempotency:")],
                        f"promoted-from:{source_scope}",
                    ],
                    source=f"{source}:promote"[:200],
                    structured={
                        key: entry_data.get(key)
                        for key in (
                            "task_type",
                            "goal",
                            "constraints",
                            "decision",
                            "outcome",
                            "confidence",
                            "toolchain",
                            "failure_reason",
                        )
                    },
                )[0]

            def transfer_entry():
                if lineage.desktop_scope.managed():
                    promoted_id = lineage.promote(self, (source_scope, source_scope_key),
                                                  (target_scope, target_scope_key), normalized_id,
                                                  operation_id, moved, publish, independent=independent)
                else:
                    entry = self._get_raw(source_scope, source_scope_key, normalized_id)
                    if entry is None:
                        raise KeyError(f"memory not found: {normalized_id}")
                    promoted_id = str(publish(entry).id)
                    if moved:
                        origin = self._scope_path(source_scope, source_scope_key)
                        with lineage._moving({"from": origin.relative_to(self.workdir).as_posix(),
                                              "source": entry.id, "revision": lineage.revision(entry)}):
                            self._delete_raw(source_scope, source_scope_key, normalized_id)
                return promoted_id

            promoted_id = await _storage_call(transfer_entry)
            result = {
                "operation_id": operation_id,
                "scope": source_scope,
                "scope_key": source_scope_key,
                "memory_id": normalized_id,
                "target_scope": target_scope,
                "target_scope_key": target_scope_key,
                "promoted_memory_id": promoted_id,
                "moved": moved,
                "independent": independent,
            }
            await self._after(
                HookEvent.MEMORY_PROMOTE_AFTER,
                {**result, "source": source},
            )
            return result
        except BaseException as exc:
            await self._error(
                operation="promote",
                operation_id=operation_id,
                scope=source_scope,
                scope_key=source_scope_key,
                error=exc,
            )
            raise

    def _scope_path(self, scope: str, scope_key: str) -> Path:
        manager = self._manager(scope)
        if scope == "global":
            return Path(manager._memory_path(self.workdir))
        return Path(manager._path(scope_key, self.workdir))

    async def maintain_global(self, action, *, threshold=0.85, archive_days=90):
        """Operator-only maintenance. Hooks run outside the storage transaction."""
        from .maintenance import maintain_global

        operation_id = uuid.uuid4().hex
        read = action == "stats"
        operation = "recall" if read else "write"
        payload = dict(operation_id=operation_id, scope="global", scope_key="")
        extra = dict(source="memory_cleanup", maintenance=action)
        try:
            request = await self._before(
                HookEvent.MEMORY_RECALL_BEFORE if read else HookEvent.MEMORY_WRITE_BEFORE,
                **payload, extra=extra, request=dict(threshold=threshold, archive_days=archive_days),
            )
            result = await _storage_call(
                maintain_global, self.workdir, action, threshold=float(request.get("threshold", threshold)),
                archive_days=int(request.get("archive_days", archive_days)),
            )
            await self._after(
                HookEvent.MEMORY_RECALL_AFTER if read else HookEvent.MEMORY_WRITE_AFTER,
                {**payload, **extra, "count": result.get("count", result.get("after", 0)),
                 "merged": result.get("merged", 0), "archived": result.get("archived", 0)},
            )
            return result
        except BaseException as exc:
            await self._error(operation=operation, error=exc, **payload)
            raise

    async def cleanup_scope(
        self,
        *,
        scope: str,
        scope_key: str = "",
        source: str = "host",
        allow_rejection: bool = True,
    ) -> dict[str, Any]:
        scope, scope_key = self._normalize_scope(scope, scope_key)
        operation_id = uuid.uuid4().hex
        try:
            base = self._scope_path(scope, scope_key)
            legacy = None
            if scope == "worker" and not lineage.desktop_scope.managed():
                legacy = WorkerMemoryManager._legacy_path(scope_key, self.workdir)

            def snapshot():
                source_path = legacy if legacy is not None and not base.exists() else base
                version = None
                count = 0
                if source_path.exists():
                    with file_transaction(source_path):
                        version = store_version(source_path)
                        if version is not None:
                            with source_path.open(encoding="utf-8") as stream:
                                records = json.load(stream)
                            if not isinstance(records, list) or len(self._manager(scope)._deserialize(records)) != len(records):
                                raise ValueError("Invalid memory records; refusing to delete the scope")
                            count = len(records)
                return source_path, version, count

            source_path, version, count = await _storage_call(snapshot)
            await self._before(
                HookEvent.MEMORY_DELETE_BEFORE,
                operation_id=operation_id,
                scope=scope,
                scope_key=scope_key,
                request={"count": count},
                extra={"source": source, "cleanup_scope": True},
                allow_rejection=allow_rejection,
            )

            def cleanup():
                removed_files = []
                if base.parent.is_dir() or version is not None:
                    with file_transaction(base), publication_guard(self.workdir):
                        current_source = legacy if legacy is not None and not base.exists() else base
                        if current_source != source_path or store_version(current_source) != version:
                            raise MemoryServiceError("Memory changed during cleanup; retry with the current records")
                        lineage.cleanup(self.workdir, base)
                        removed_files = FaissVectorStore.remove(base, legacy=True)
                        statistics = usage.usage_path(base)
                        if statistics.is_file():
                            statistics.unlink()
                            removed_files.append(statistics.name)
                        archive = base.with_name(base.name + ".archive")
                        if archive.exists():
                            if archive.is_dir():
                                shutil.rmtree(archive)
                            else:
                                archive.unlink()
                            removed_files.append(archive.name)
                        if scope == "global":
                            manual_archive = base.with_name("memory_archive.json")
                            if manual_archive.is_file():
                                manual_archive.unlink()
                                removed_files.append(manual_archive.name)
                        if legacy is not None and legacy.is_file():
                            # An explicit empty worker store prevents another migration from team storage.
                            if count or not base.is_file():
                                atomic_write_json(base, [])
                        elif base.exists():
                            base.unlink()
                            removed_files.insert(0, base.name)
                return removed_files

            removed_files = await _storage_call(cleanup)
            result = {
                "operation_id": operation_id,
                "scope": scope,
                "scope_key": scope_key,
                "deleted_count": count,
                "removed_files": removed_files,
            }
            await self._after(
                HookEvent.MEMORY_DELETE_AFTER,
                {**result, "source": source, "cleanup_scope": True},
            )
            return result
        except BaseException as exc:
            await self._error(
                operation="cleanup_scope",
                operation_id=operation_id,
                scope=scope,
                scope_key=scope_key,
                error=exc,
            )
            raise


__all__ = [
    "MEMORY_SCOPES",
    "MemoryOperationRejected",
    "MemoryServiceError",
    "ScopedMemoryService",
    "memory_target",
]
