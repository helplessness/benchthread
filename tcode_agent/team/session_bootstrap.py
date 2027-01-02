"""Bootstrap fixed team workers for every session execution entry point."""

from __future__ import annotations

from typing import Any, Optional

from .catalog import TeamCatalog, TeamCatalogEntry
from .fixed_workers import FixedWorkerSpec, ensure_fixed_worker
from .team_config import fixed_config, worker_session_prefixes


async def _ensure_catalog_workers(
    *,
    session_id: str,
    workdir: str,
    team_entry: TeamCatalogEntry,
    owner: Optional[dict[str, Any]] = None,
) -> list[str]:
    from ..agent.agents import BuiltinAgents

    workers = list(team_entry.workers or ())
    if not workers:
        return []
    created: list[str] = []
    session_prefix = worker_session_prefixes(team_entry)[0]
    team_key = str(team_entry.key or "").strip() or session_prefix
    runtime_agent = str(team_entry.runtime_agent or team_key).strip()

    from .worker_scoper import WorkerScoper
    config = fixed_config(team_entry)
    definitions = {w["name"]: w for w in config.get("workers", [])}
    for worker in workers:
        worker_name = str(worker.name or "").strip().lower()
        if not worker_name or not bool(worker.enabled):
            continue
        agent_name = str(worker.agent_name or "").strip() or worker_name
        definition = definitions.get(worker_name)
        if definition:
            definition = {**definition, **{k: definition.get(k) or config.get(k, "")
                                           for k in ("execution_domain", "workspace_strategy")}}
            # Re-register scoped roles on restart even when their sessions already exist.
            agent = WorkerScoper.build_from_config(definition, workdir=workdir)
            agent_name = agent.name
            BuiltinAgents.register_custom(agent, source=team_entry.source)
        if (
            BuiltinAgents.get(agent_name) is None
            and BuiltinAgents.get(f"worker_{worker_name}") is not None
        ):
            agent_name = f"worker_{worker_name}"
        if BuiltinAgents.get(agent_name) is None:
            continue

        metadata = dict(worker.metadata or {})
        if definition:
            metadata.update({k: definition[k] for k in ("execution_domain", "workspace_strategy")})
            if definition.get("resident_generalist"):
                metadata.update(shared_memory_key=f"{runtime_agent}:{worker_name}",
                                shared_memory_source=f"worker:{worker_name}",
                                task_child_policy="ephemeral", resident_generalist=True)
        metadata.setdefault("team_key", team_key)
        metadata.setdefault("team_worker_name", worker_name)
        metadata.setdefault("resident_worker", bool(worker.resident))
        metadata.setdefault(
            "execution_domain",
            str(metadata.get("domain") or team_key).strip(),
        )
        metadata.setdefault(
            "workspace_strategy",
            str(metadata.get("strategy") or "isolated").strip(),
        )
        spec = FixedWorkerSpec(
            name=worker_name,
            role=str(worker.role or worker_name),
            agent_name=agent_name,
            team_id=session_id,
            workdir=workdir,
            session_prefix=session_prefix,
            tenant_id=str((owner or {}).get("tenant_id") or ""),
            user_id=str((owner or {}).get("user_id") or ""),
            workspace_id=str((owner or {}).get("workspace_id") or ""),
            permission_preset=str(worker.permission_preset or "developer"),
            deletable=bool(worker.deletable),
            memory_key=f"{runtime_agent}:{worker_name}",
            skill_tags=[team_key, worker_name, *list(worker.skill_tags or ())],
            peer_whitelist=list(worker.peer_whitelist or ()),
            metadata=metadata,
        )
        if await ensure_fixed_worker(spec):
            created.append(spec.session_id)
    return created


async def ensure_session_team_workers(
    *,
    session_id: str,
    agent_name: str,
    workdir: str,
    owner: Optional[dict[str, Any]] = None,
) -> list[str]:
    """Idempotently initialize a team's workers regardless of launch surface."""

    entry = TeamCatalog.get_by_agent_name(agent_name, available_only=False)
    if entry is None:
        return []
    return await _ensure_catalog_workers(
        session_id=session_id,
        workdir=workdir,
        team_entry=entry,
        owner=owner,
    )
