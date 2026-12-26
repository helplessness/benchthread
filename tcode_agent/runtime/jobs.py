"""统一 Job Provider、Owner、Cursor、Cancel 与脱敏输出合同。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from typing import Any, Optional, Protocol, runtime_checkable

from .task_runtime import TASK_RUNTIME_TERMINAL_STATUSES, TaskRuntimeStore
from .task_runtime_db import owner_from_metadata


class JobAccessError(PermissionError):
    """表示 Job 不存在、Owner 不匹配或请求缺少工作区边界。"""


class JobNotFoundError(JobAccessError):
    """仅表示索引中没有记录，不包括归属失败或引用歧义。"""


class JobCursorConflict(RuntimeError):
    """表示调用方基于过期 Cursor 请求了有副作用的 Job 操作。"""


class JobCancellationUnsupported(RuntimeError):
    """表示 Provider 没有声明可验证的后端取消能力。"""


@dataclass(frozen=True, slots=True)
class JobOwner:
    """Job 访问必须同时匹配的租户、用户和工作区三元组。"""

    tenant_id: str
    user_id: str
    workspace_id: str

    def __post_init__(self) -> None:
        """拒绝不完整 Owner，避免空值退化为跨工作区查询。"""

        if not all(
            str(value or "").strip()
            for value in (self.tenant_id, self.user_id, self.workspace_id)
        ):
            raise JobAccessError("job owner requires tenant_id, user_id, and workspace_id")

    def to_dict(self) -> dict[str, str]:
        """返回可序列化但不包含任何认证凭据的 Owner。"""

        return asdict(self)


@dataclass(frozen=True, slots=True)
class JobEvent:
    """提供单调 Cursor 的脱敏 Job 生命周期事件。"""

    cursor: int
    event_id: str
    status: str
    phase: str
    created_at: float
    metadata: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        """返回 API 使用的事件字典。"""

        return asdict(self)


@dataclass(frozen=True, slots=True)
class JobRecord:
    """跨后端一致的 Job 查询投影。"""

    job_id: str
    provider: str
    owner: JobOwner
    session_id: str
    external_id: str
    status: str
    phase: str
    cursor: int
    created_at: float
    updated_at: float
    cancellation_supported: bool
    metadata: dict[str, Any]
    attempt: int = 1
    revision: int = 1

    def to_dict(self) -> dict[str, Any]:
        """返回包含 Owner、Cursor 和脱敏元数据的稳定 API 投影。"""

        return asdict(self)


def redact_job_value(value: Any, *, key: str = "", depth: int = 0) -> Any:
    """递归删除 Job 诊断中的认证凭据并限制输出深度与规模。"""

    from .telemetry import redact_telemetry_value

    return redact_telemetry_value(
        value,
        key=key,
        depth=depth,
        text_limit=4_000,
        list_limit=100,
        dict_limit=100,
        depth_limit=6,
    )


@runtime_checkable
class JobProvider(Protocol):
    """所有 Job 后端必须实现的最小宿主合同。"""

    @property
    def name(self) -> str:
        """返回稳定 Provider 名称。"""

        ...

    async def read(self, job_id: str, owner: JobOwner) -> JobRecord:
        """按 Owner 返回一个 Job 的当前投影。"""

        ...

    async def events(
        self,
        job_id: str,
        owner: JobOwner,
        *,
        after_cursor: int = 0,
        limit: int = 100,
    ) -> tuple[JobEvent, ...]:
        """返回指定 Cursor 之后的有界事件。"""

        ...

    async def cancel(
        self,
        job_id: str,
        owner: JobOwner,
        *,
        expected_cursor: int,
    ) -> JobRecord:
        """在 Cursor 比较成功后请求后端取消。"""

        ...


JobCanceller = Callable[[dict[str, Any], JobOwner], Awaitable[None]]


class TaskRuntimeJobProvider:
    """把现有 TaskRuntime 聚合索引适配为统一 Job Provider。

    该适配器可读取 MCP Job、Workflow 和其他已进入 TaskRuntimeStore 的后端。
    只有显式注册 Canceller 的 runtime_kind 才允许取消，未知后端失败关闭。
    """

    def __init__(
        self,
        *,
        workdir: Optional[str] = None,
        session_id: str = "",
        cancellers: Optional[dict[str, JobCanceller]] = None,
    ) -> None:
        """绑定 TaskRuntime 存储根、请求会话和经过审核的取消处理器。"""

        self.workdir = workdir
        self._session_id = session_id
        self._cancellers = dict(cancellers or {})

    @property
    def name(self) -> str:
        """返回聚合 Provider 的稳定名称。"""

        return "task-runtime"

    def _resolve_record(self, job_id: str) -> dict[str, Any]:
        """按 runtime_id 或外部 Job 标识查找唯一记录。"""

        normalized = str(job_id or "").strip()
        if not normalized:
            raise JobAccessError("job_id is required")
        matches = TaskRuntimeStore.find_by_reference(normalized, workdir=self.workdir)
        if not matches:
            raise JobNotFoundError("job not found")
        if len(matches) != 1:
            raise JobAccessError("job not found")
        return matches[0]

    async def _assert_owner(self, record: dict[str, Any], owner: JobOwner) -> None:
        """验证记录的会话和归属，允许旧记录从所属会话补齐归属。"""

        session_id = str(record.get("session_id") or "").strip()
        if self._session_id and session_id != self._session_id:
            raise JobAccessError("job session mismatch")
        metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
        actual = owner_from_metadata(metadata)
        from ..server.server_discovery import configured
        if configured() and not all(actual.values()):
            raise JobAccessError("job has no verified owner")
        if session_id and not all(actual.values()):
            from ..session.manager import SessionManager

            session = await SessionManager.get(
                session_id,
                tenant_id=owner.tenant_id,
                user_id=owner.user_id,
                workspace_id=owner.workspace_id,
            )
            if session is not None:
                actual = owner.to_dict()
        if actual != owner.to_dict():
            raise JobAccessError("job owner mismatch")

    def _record_projection(self, record: dict[str, Any], owner: JobOwner) -> JobRecord:
        """把 TaskRuntime 行转换为无 Secret 的 JobRecord。"""

        runtime_kind = str(record.get("runtime_kind") or "runtime").strip()
        return JobRecord(
            job_id=str(record.get("runtime_id") or ""),
            provider=runtime_kind,
            owner=owner,
            session_id=str(record.get("session_id") or ""),
            external_id=str(record.get("external_id") or ""),
            status=str(record.get("status") or ""),
            phase=str(record.get("phase") or ""),
            cursor=max(0, int(record.get("event_count", 0) or 0)),
            created_at=float(record.get("created_at", 0.0) or 0.0),
            updated_at=float(record.get("updated_at", 0.0) or 0.0),
            cancellation_supported=runtime_kind in self._cancellers,
            metadata=redact_job_value(record.get("metadata") or {}),
        )

    async def read(self, job_id: str, owner: JobOwner) -> JobRecord:
        """读取一个 Owner 可见的统一 Job 投影。"""

        record = await asyncio.to_thread(self._resolve_record, job_id)
        await self._assert_owner(record, owner)
        # Station projections revalidate session visibility and load the timeline.
        # A short state lock must not block the event loop or fail as a conflict.
        return await asyncio.to_thread(self._record_projection, record, owner)

    async def events(
        self,
        job_id: str,
        owner: JobOwner,
        *,
        after_cursor: int = 0,
        limit: int = 100,
    ) -> tuple[JobEvent, ...]:
        """为历史 TaskRuntime 事件附加确定性的单调 Cursor。"""

        record = await asyncio.to_thread(self._resolve_record, job_id)
        await self._assert_owner(record, owner)
        runtime_id = str(record.get("runtime_id") or "")
        start = max(0, int(after_cursor))
        bounded_limit = max(1, min(int(limit), 500))
        return await asyncio.to_thread(self._read_event_page, runtime_id, start, bounded_limit)

    def _read_event_page(self, runtime_id: str, start: int, limit: int) -> tuple[JobEvent, ...]:
        return tuple(
            JobEvent(
                cursor=cursor,
                event_id=str(event.get("event_id") or ""),
                status=str(event.get("status") or ""),
                phase=str(event.get("phase") or ""),
                created_at=float(event.get("created_at", 0.0) or 0.0),
                metadata=redact_job_value(event.get("metadata") or {}),
            )
            for cursor, event in TaskRuntimeStore.event_page(runtime_id, start, limit, workdir=self.workdir)
        )

    async def cancel(
        self,
        job_id: str,
        owner: JobOwner,
        *,
        expected_cursor: int,
    ) -> JobRecord:
        """以 Cursor CAS 调用经过审核的后端，返回当前可证实的状态。"""

        record = await asyncio.to_thread(self._resolve_record, job_id)
        await self._assert_owner(record, owner)
        current_cursor = max(0, int(record.get("event_count", 0) or 0))
        if int(expected_cursor) != current_cursor:
            raise JobCursorConflict(
                f"job cursor changed: expected {expected_cursor}, current {current_cursor}"
            )
        status = str(record.get("status") or "").strip().lower()
        if status in TASK_RUNTIME_TERMINAL_STATUSES:
            return self._record_projection(record, owner)
        runtime_kind = str(record.get("runtime_kind") or "runtime").strip()
        canceller = self._cancellers.get(runtime_kind)
        if canceller is None:
            raise JobCancellationUnsupported(
                f"job provider {runtime_kind!r} has no verified cancellation adapter"
            )
        await canceller(dict(record), owner)
        # A request receipt is not a terminal execution receipt. The authorized
        # writer publishes the verified result (which may also be success).
        return await self.read(job_id, owner)


def job_contract_document() -> dict[str, Any]:
    """返回第三批 Job 统一合同的无业务载荷说明。"""

    return {
        "schema_version": 1,
        "contract_id": "tcode.jobs.v1",
        "owner_fields": ["tenant_id", "user_id", "workspace_id"],
        "states": [
            "queued",
            "running",
            "waiting_user",
            "waiting_review",
            "waiting_external",
            "collecting",
            "blocked",
            "completed",
            "failed",
            "cancelled",
        ],
        "cursor": "monotonic-event-index",
        "cancel": "owner-and-expected-cursor-required",
        "unknown_backend_cancel": "fail-closed",
        "diagnostics": "bounded-and-secret-redacted",
    }


__all__ = [
    "JobAccessError",
    "JobNotFoundError",
    "JobCancellationUnsupported",
    "JobCursorConflict",
    "JobEvent",
    "JobOwner",
    "JobProvider",
    "JobRecord",
    "TaskRuntimeJobProvider",
    "job_contract_document",
    "redact_job_value",
]
