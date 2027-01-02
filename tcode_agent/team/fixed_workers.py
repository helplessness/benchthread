"""固定团队 Worker 的统一创建辅助。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from ..session.manager import SessionManager
from .registry import WorkerRegistry
from .team_config import WORKER_PARENT_LENGTH


@dataclass
class FixedWorkerSpec:
    name: str
    role: str
    agent_name: str
    team_id: str
    workdir: str
    session_prefix: str
    tenant_id: str = ""
    user_id: str = ""
    workspace_id: str = ""
    permission_preset: str = "developer"
    deletable: bool = False
    memory_key: str = ""
    skill_tags: list[str] = field(default_factory=list)
    peer_whitelist: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def session_id(self) -> str:
        return f"{self.session_prefix}-{self.team_id[:WORKER_PARENT_LENGTH]}-{self.name}"

    @property
    def title(self) -> str:
        return f"[固定] {self.role}"


async def ensure_fixed_worker(spec: FixedWorkerSpec) -> bool:
    """确保固定 Worker 的 session 和注册表项存在。

    返回值：
    - True: 本次新创建了 WorkerRegistry 项
    - False: 已存在，仅做了对齐/补全
    """

    owner_kwargs = {
        key: value
        for key, value in {
            "tenant_id": spec.tenant_id,
            "user_id": spec.user_id,
            "workspace_id": spec.workspace_id,
        }.items()
        if str(value or "").strip()
    }
    session_metadata = {
        **dict(spec.metadata or {}),
        "team_worker_registration": {
            "name": spec.name,
            "role": spec.role,
            "permission_preset": spec.permission_preset,
            "deletable": spec.deletable,
            "memory_key": spec.memory_key,
            "skill_tags": list(spec.skill_tags or []),
            "peer_whitelist": list(spec.peer_whitelist or []),
        },
    }

    # A matching title, display name or agent type is never proof of ownership.
    # Rebind only the deterministic slot. A stale registry row must not take
    # another session's history with it when it is removed.
    existing = WorkerRegistry.get(spec.session_id)
    if existing and (existing.team_id != spec.team_id or existing.name != spec.name.lower()):
        raise ValueError("Fixed worker registration belongs to a different team")
    session = await SessionManager.get(spec.session_id, **owner_kwargs)
    if not session and await SessionManager.get(spec.session_id):
        raise ValueError("Fixed worker session belongs to a different owner")
    if session:
        metadata = session.metadata or {}
        if (session.parent_id != spec.team_id or session.agent_name != spec.agent_name
                or WorkerRegistry.has_other_purpose(metadata)):
            raise ValueError("Fixed worker session does not match this team role")

        def reactivate(current):
            current.title = spec.title
            current.workdir = spec.workdir
            current.metadata.pop("team_worker_detached", None)
            current.metadata.update(session_metadata)

        await SessionManager.mutate(spec.session_id, reactivate, **owner_kwargs)
    else:
        await SessionManager.create(
            session_id=spec.session_id, parent_id=spec.team_id, agent_name=spec.agent_name,
            title=spec.title, workdir=spec.workdir, **owner_kwargs, metadata=session_metadata,
        )

    for worker in WorkerRegistry.list_for_team(spec.team_id):
        if worker.name != spec.name.lower() or worker.session_id == spec.session_id:
            continue
        from .coordinator import worker_task_active
        if worker_task_active(worker.session_id):
            raise RuntimeError("A worker with this name is still running")
        previous = await SessionManager.get(worker.session_id, **owner_kwargs)
        if (previous and previous.parent_id == spec.team_id
                and not WorkerRegistry.has_other_purpose(previous.metadata or {})
                and (previous.metadata or {}).get("team_worker_registration")):
            await SessionManager.mutate(worker.session_id, lambda item: item.metadata.update(team_worker_detached=True), **owner_kwargs)
        await WorkerRegistry.delete(worker.session_id)

    if existing:
        from .coordinator import worker_task_active
        stale_busy = existing.status in {"busy", "running"} and not worker_task_active(existing.session_id)
        await WorkerRegistry.update(
            existing.session_id, role=spec.role, permission_preset=spec.permission_preset,
            deletable=spec.deletable, memory_key=spec.memory_key or None,
            skill_tags=list(spec.skill_tags or []), peer_whitelist=list(spec.peer_whitelist or []),
            **({"status": "idle", "current_task": None} if stale_busy else {}),
        )
        return False

    await WorkerRegistry.create_worker(
        team_id=spec.team_id,
        name=spec.name,
        role=spec.role,
        session_id=spec.session_id,
        permission_preset=spec.permission_preset,
        deletable=spec.deletable,
        memory_key=spec.memory_key or None,
        skill_tags=list(spec.skill_tags or []),
        peer_whitelist=list(spec.peer_whitelist or []),
    )
    return True
