#!/usr/bin/env python3
"""Claim bridge tasks from Shared Tracker and execute them via job-protocol-mcp."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Optional

import aiohttp

from . import tracker_worker
from .job_receipt import decode_job_receipt
from .tracker_worker import get_task as _get_task, post as _tracker_post

TCODE_ROOT = Path(__file__).resolve().parents[2]
tracker_worker.load_worker_env(TCODE_ROOT)


from tcode_agent.config.manager import ConfigManager  # noqa: E402
from tcode_agent.mcp.manager_auto import MCPManager  # noqa: E402
from tcode_agent.runtime.tool_progress import (  # noqa: E402
    coerce_tool_progress_event,
    parse_tool_progress_line,
)


_PROCESS_WORKER_ID = f"bridge-{uuid.uuid4().hex[:8]}"
_local_worker_token = ""


def _worker_id() -> str:
    return str(os.environ.get("TCODE_BRIDGE_WORKER_ID", "") or "").strip() or _PROCESS_WORKER_ID


def _allowed_servers() -> list[str]:
    from tcode_agent.mcp.executor_config import bridge_allowed_servers

    return bridge_allowed_servers()


def _poll_interval() -> float:
    return tracker_worker.poll_interval("TCODE_BRIDGE_POLL_SECONDS")


def _lease_seconds() -> int:
    return tracker_worker.lease_seconds("TCODE_BRIDGE_LEASE_SECONDS")


def _resolve_bridge_mcp_config() -> str:
    from ..server.managed_job_protocol import bridge_config_paths, configured_bridge_gateway

    workdir = os.environ.get("TCODE_WORKDIR") or str(TCODE_ROOT)
    _, current, preferred, _ = bridge_config_paths(workdir)
    path, _ = configured_bridge_gateway(workdir)
    return path or str(current or preferred)


def _stringify_summary(payload: Any) -> str:
    if isinstance(payload, dict):
        structured = payload.get("structuredContent")
        if structured is not None:
            payload = structured
    try:
        text = json.dumps(payload, ensure_ascii=False, indent=2)
    except Exception:
        text = str(payload or "")
    return text[:4000]


def _extract_tool_progress(payload: Any) -> Optional[dict[str, Any]]:
    """Read progress from common TMCP fields or captured job output."""

    mappings: list[dict[str, Any]] = []
    text_candidates: list[str] = []

    def _walk(value: Any, *, depth: int = 0, key: str = "") -> None:
        if depth > 4:
            return
        if isinstance(value, dict):
            mappings.append(value)
            for child_key, child in value.items():
                _walk(child, depth=depth + 1, key=str(child_key or "").lower())
            return
        if isinstance(value, list):
            for child in value[-200:]:
                _walk(child, depth=depth + 1, key=key)
            return
        if isinstance(value, str) and key in {
            "stdout",
            "stderr",
            "output",
            "log",
            "logs",
            "tail",
            "stdout_tail",
            "stderr_tail",
            "output_tail",
            "message",
        }:
            text_candidates.append(value[-100_000:])

    _walk(payload)

    for mapping in mappings:
        nested = mapping.get("tool_progress")
        if isinstance(nested, dict):
            event = coerce_tool_progress_event(nested)
            if event is not None:
                return event.to_dict()

        progress_value = mapping.get("progress")
        if isinstance(progress_value, dict):
            event = coerce_tool_progress_event(
                {
                    "message": progress_value.get("message")
                    or progress_value.get("text")
                    or mapping.get("message"),
                    "current": progress_value.get("current")
                    if progress_value.get("current") is not None
                    else progress_value.get("progress"),
                    "total": progress_value.get("total"),
                    "unit": progress_value.get("unit"),
                    "seq": progress_value.get("seq"),
                    "stream": "mcp",
                    "status": progress_value.get("status") or "running",
                }
            )
            if event is not None:
                return event.to_dict()

        current = mapping.get("current")
        if current is None and isinstance(progress_value, (int, float)):
            current = progress_value
        total = mapping.get("total")
        if current is not None:
            event = coerce_tool_progress_event(
                {
                    "message": mapping.get("progress_message") or mapping.get("message"),
                    "current": current,
                    "total": total,
                    "unit": mapping.get("unit"),
                    "seq": mapping.get("seq"),
                    "stream": "mcp",
                    "status": "running",
                }
            )
            if event is not None:
                return event.to_dict()

    for text in reversed(text_candidates):
        for line in reversed(text.splitlines()):
            event = parse_tool_progress_line(line, stream="mcp")
            if event is not None:
                return event.to_dict()
    return None


async def _claim_next(session: aiohttp.ClientSession) -> Optional[dict[str, Any]]:
    allowed = _allowed_servers()
    # Plugin targets live in the local broker, not the static executor config.
    # The management credential is host-only; this does not expose it to agents.
    plugin_enabled = os.environ.get('TCODE_PLUGIN_ASYNC_ENABLED', '1') != '0'
    if plugin_enabled or os.environ.get("TCODE_INTERNAL_JOB_PROTOCOL_URL"):
        try:
            from tcode_agent.plugins.async_targets import gateway, registration_key
            catalog = await asyncio.wait_for(gateway('GET', '/api/v1/target-registrations'), timeout=2)
            registered = {registration_key(name) for name in catalog.get("servers", [])} if plugin_enabled else set()
            allowed = sorted(set(allowed) | registered)
            if os.environ.get("TCODE_INTERNAL_JOB_PROTOCOL_URL"):
                configured = set(catalog.get("configured_servers", []))
                for key in ("SYMPHONY_ROUTED_MCP_SERVERS", "TCODE_BRIDGE_ALLOWED_SERVERS"):
                    restriction = {name.strip() for name in os.environ.get(key, "").split(",") if name.strip()}
                    if restriction:
                        configured.intersection_update(restriction)
                allowed = sorted(configured | registered)
        except Exception:
            if os.environ.get("TCODE_INTERNAL_JOB_PROTOCOL_URL"):
                return None  # Do not claim an old target the local gateway cannot execute.
    if not allowed:
        return None
    return await tracker_worker.claim_next(
        session, channel="bridge", worker_id=_worker_id(),
        lease_seconds=_lease_seconds(), allowed_servers=allowed,
    )


async def _heartbeat(
    session: aiohttp.ClientSession,
    task_id: str,
    claim_token: str,
    *,
    status: str = "running",
    workspace_patch: Optional[dict[str, Any]] = None,
    result_summary: str = "",
    error_summary: str = "",
    scope: Optional[dict[str, str]] = None,
) -> dict[str, Any]:
    return await tracker_worker.heartbeat(
        session, task_id, claim_token, worker_id=_worker_id(), lease_seconds=_lease_seconds(),
        status=status, workspace_patch=workspace_patch, result_summary=result_summary,
        error_summary=error_summary, scope=scope,
    )


async def _attach_job_ref(
    session: aiohttp.ClientSession,
    task_id: str,
    claim_token: str,
    job_ref: dict[str, Any],
    workspace_patch: Optional[dict[str, Any]] = None,
    scope: Optional[dict[str, str]] = None,
) -> dict[str, Any]:
    data = await _tracker_post(
        session,
        f"/api/tracker/tasks/{task_id}/attach-job-ref",
        {
            "claim_token": claim_token,
            "worker_id": _worker_id(),
            "job_ref": job_ref,
            "workspace_patch": workspace_patch or {},
        },
        scope,
    )
    return data.get("task") if isinstance(data.get("task"), dict) else {}


async def _complete(
    session: aiohttp.ClientSession,
    task_id: str,
    claim_token: str,
    *,
    result_summary: str,
    workspace_patch: Optional[dict[str, Any]] = None,
    job_ref: Optional[dict[str, Any]] = None,
    scope: Optional[dict[str, str]] = None,
) -> None:
    await _tracker_post(
        session,
        f"/api/tracker/tasks/{task_id}/complete",
        {
            "claim_token": claim_token,
            "result_summary": result_summary,
            "workspace_patch": workspace_patch or {},
            "job_ref": job_ref or {},
        },
        scope,
    )


async def _fail(
    session: aiohttp.ClientSession,
    task_id: str,
    claim_token: str,
    *,
    error_summary: str,
    workspace_patch: Optional[dict[str, Any]] = None,
    job_ref: Optional[dict[str, Any]] = None,
    scope: Optional[dict[str, str]] = None,
) -> None:
    await _tracker_post(
        session,
        f"/api/tracker/tasks/{task_id}/fail",
        {
            "claim_token": claim_token,
            "error_summary": error_summary,
            "workspace_patch": workspace_patch or {},
            "job_ref": job_ref or {},
        },
        scope,
    )


async def _cancel(
    session: aiohttp.ClientSession,
    task_id: str,
    claim_token: str,
    *,
    result_summary: str,
    workspace_patch: Optional[dict[str, Any]] = None,
    scope: Optional[dict[str, str]] = None,
) -> None:
    await _tracker_post(
        session,
        f"/api/tracker/tasks/{task_id}/cancel",
        {
            "claim_token": claim_token,
            "result_summary": result_summary,
            "workspace_patch": workspace_patch or {},
            "source": "bridge_worker",
        },
        scope,
    )


async def _init_mcp(cwd: str) -> None:
    if not os.environ.get("TCODE_INTERNAL_JOB_PROTOCOL_URL"):
        os.environ["TCODE_MCP_CONFIG"] = _resolve_bridge_mcp_config()
    ConfigManager.clear()
    ConfigManager.load(cwd)
    if not MCPManager.is_initialized():
        await MCPManager.initialize(workdir=cwd)
    # Only protocol ping/handshake may be repeated, before submit_started is set.
    # A failure during submit_job still follows submission_unknown, never replay.
    await MCPManager.ensure_session("job-protocol-mcp")


def _job_request_scope(submit_input: dict[str, Any]) -> dict[str, Any]:
    fields = (
        "issuer",
        "agent_id",
        "subject",
        "tenant_id",
        "user_id",
        "workspace_id",
        "capabilities",
        "workspace_grant",
    )
    return {
        key: submit_input[key]
        for key in fields
        if submit_input.get(key) not in (None, "", [])
    }


async def _terminate_job(job_ref: dict[str, Any]) -> None:
    try:
        await MCPManager.call_tool(
            "job-protocol-mcp",
            "terminate_job",
            {
                "input": {
                    "job_id": str(job_ref.get("job_id", "") or ""),
                    "process_id": str(job_ref.get("process_id", "") or ""),
                    "job_token": str(job_ref.get("job_token", "") or ""),
                    **dict(job_ref.get("request_scope") or {}),
                }
            },
        )
    except Exception:
        pass


def _personal_workspace(workspace, scope, cwd):
    """Use the tracker lease, never model arguments or the worker's process root."""
    from tcode_agent.workspace_lifecycle import managed_workspace_storage_root, managed_workspace_owner_from_path

    if not (workspace.get("input_file_contract") or {}).get("binding_fingerprint"):
        return None
    fields = ("tenant_id", "user_id", "workspace_id")
    owner = tuple((scope or {}).get(key) for key in fields)
    if not all(isinstance(part, str) and part and part not in (".", "..") and Path(part).name == part
               for part in owner) or owner != tuple(workspace.get(key) for key in fields):
        raise ValueError("任务领取范围与个人文件归属不一致")
    root = managed_workspace_storage_root(cwd)
    directory = root.joinpath(*owner) if root is not None else None
    if (directory is None or not directory.is_dir() or directory.resolve() != directory
            or managed_workspace_owner_from_path(directory, server_workdir=cwd) != owner):
        raise ValueError("任务原工作区不可用，未读取个人文件")
    control = (workspace.get("protein_run") or {}).get("control_workdir")
    if control and Path(control).resolve() != directory:
        raise ValueError("任务控制目录与个人文件归属不一致")
    return directory


async def _registered_submission(submit):
    """A prefix reserves a name. Only the host registry can bind it to a job."""
    from tcode_agent.plugins.async_targets import gateway, registration_key, reserved_name

    server = submit.get("target_server")
    if not reserved_name(server):
        return False
    identifier = registration_key(server)
    if os.environ.get("TCODE_PLUGIN_ASYNC_ENABLED", "1") == "0":
        raise PermissionError("插件任务未启用")
    record = await asyncio.wait_for(gateway("GET", f"/api/v1/target-registrations/{identifier}"), timeout=10)
    user, tenant = submit.get("user_id"), submit.get("tenant_id")
    if (not user or not tenant or record.get("owner") != f"{tenant}/{user}"
            or record.get("server") != identifier or not record.get("version")
            or submit.get("target_version", record["version"]) != record["version"]
            or not any(t.get("name") == submit.get("target_tool") for t in record.get("tools", []))):
        raise PermissionError("任务注册、所有者或版本已变化，未派发")
    return True


async def _validate_submission(submit, approved):
    """Check the exact post-transport wire arguments, without authorizing new reads."""
    from tcode_agent.mcp._proxy import _extract_contract_payload, _target_contract_validation_enabled

    if not approved and not _target_contract_validation_enabled():
        return
    server, tool = submit["target_server"], submit["target_tool"]
    request = {"target_server": server, "target_tool": tool, "arguments": submit["arguments"],
               "detail": "compact", "fields": [],
               **{k: submit[k] for k in ("issuer", "subject", "tenant_id", "user_id", "workspace_id") if k in submit}}
    raw = await asyncio.wait_for(MCPManager.call_tool(
        "job-protocol-mcp", "describe_target_tool", {"input": request}), timeout=15)
    result = _extract_contract_payload(raw)
    validation = result.get("validation")
    if (result.get("ok") is not True or not isinstance(validation, dict) or validation.get("valid") is not True
            or (result.get("target_server", server), result.get("target_tool", tool)) != (server, tool)
            or (submit.get("target_version") and submit["target_version"] != result.get("target_version"))
            or any(approved.get(k) and result.get(k) != approved[k] for k in (
                "files_hash", "schema_hash", "binding_fingerprint", "target_version", "literal_arguments"))):
        raise ValueError("提交参数与当前工具契约或获批绑定不符，未派发")


async def _run_task(session: aiohttp.ClientSession, task: dict[str, Any]) -> None:
    task_id = str(task.get("task_id", "") or task.get("id", "") or "").strip()
    claim_token = str(task.get("claim_token", "") or "").strip()
    scope = task.get("_tracker_scope") if isinstance(task.get("_tracker_scope"), dict) else None
    if not task_id or not claim_token:
        return

    if (task.get("job_ref") or {}).get("job_id") or (task.get("workspace") or {}).get("job_id") or (task.get("workspace") or {}).get("local_submission"):
        # An existing remote execution is reconciled by the backend, never submitted again.
        return

    submit_input = task.get("submit_input")
    if not isinstance(submit_input, dict) or not submit_input:
        await _fail(
            session,
            task_id,
            claim_token,
            error_summary="tracker task is missing submit_input",
            scope=scope,
        )
        return

    cwd = str(os.environ.get("TCODE_WORKDIR", TCODE_ROOT.as_posix()) or TCODE_ROOT.as_posix())
    job_ref: dict[str, Any] = {}
    workspace_patch: dict[str, Any] = {"execution_channel": "bridge"}
    submit_started = False
    execution_completed = False
    async def renew_lease() -> None:
        while True:
            await asyncio.sleep(max(1, _lease_seconds() / 3))
            await _heartbeat(session, task_id, claim_token, status="running", scope=scope)

    lease_task = asyncio.create_task(renew_lease())

    try:
        await asyncio.wait_for(_init_mcp(cwd), timeout=30)
        statuses = await MCPManager.get_status()
        status = statuses.get("job-protocol-mcp")
        if status is None or status.status != "connected":
            raise RuntimeError("Job Protocol 未连接，尚未发送计算请求")

        # Reuse the same boundary for queued inputs created before review/upload fixes.
        from tcode_agent.mcp.artifact_boundary import prepare_mcp_artifact_arguments
        from tcode_agent.tools.base import ToolContext
        workspace = task.get("workspace") or {}
        personal = _personal_workspace(workspace, scope, cwd)
        control = str((workspace.get("protein_run") or {}).get("control_workdir") or personal or cwd)
        execution = str(workspace.get("protein_run", {}).get("run_root") or control)
        context = ToolContext(
            session_id=str(task.get("session_id") or ""), message_id=task_id,
            agent="bridge", abort=None,
            extra={"workdir": control, "workspace_root": execution,
                   "agent_workspace": {"control_workdir": control, "execution_workdir": execution},
                   "workspace_id": submit_input.get("workspace_id") or "local",
                   **({key: scope[key] for key in ("tenant_id", "user_id", "workspace_id")} if personal else {})},
        )
        arguments = dict(submit_input.get('arguments') or {})
        if not await _registered_submission(submit_input):
            from tcode_agent.workspace.async_protein_run import queued_submission_inputs
            run_link = workspace.get("protein_run")
            bindings = None
            if isinstance(run_link, dict) and run_link:
                arguments, bindings = queued_submission_inputs(run_link, task)
            legacy_declarations = False
            if bindings is not None and (workspace.get("input_file_contract") or {}).get("binding_fingerprint"):
                from tcode_agent.workspace.input_resources import pin_input_file_contract
                pin_input_file_contract(context, str(submit_input.get("target_server") or ""),
                                        str(submit_input.get("target_tool") or ""), workspace["input_file_contract"])
            if bindings is None:
                from tcode_agent.workspace.input_resources import pin_input_file_contract
                if "input_file_contract" in workspace:
                    pin_input_file_contract(context, str(submit_input.get("target_server") or ""),
                                            str(submit_input.get("target_tool") or ""), workspace["input_file_contract"])
                else:
                    # Historical records without a Run retain their old parser;
                    # never fetch today's declaration to reinterpret their inputs.
                    legacy_declarations = True
            arguments, _ = await prepare_mcp_artifact_arguments(
                str(submit_input.get("target_server") or ""),
                str(submit_input.get("target_tool") or ""),
                arguments, context, saved_bindings=bindings, legacy_declarations=legacy_declarations,
            )
        submit_input = {**submit_input, "arguments": arguments}
        await _validate_submission(submit_input, workspace.get("input_file_contract") or {})
        submit_kwargs = {}
        if os.environ.get("TCODE_INTERNAL_JOB_PROTOCOL_URL"):
            if not _local_worker_token:
                raise PermissionError("缺少内置 Job Protocol 后台派发凭据")
            submit_kwargs["_job_worker_token"] = _local_worker_token
            # Record the lookup key before the first outbound submission.
            await _heartbeat(session, task_id, claim_token, scope=scope, workspace_patch={
                "local_submission": True,
            })
        submit_started = True
        submit_raw = await MCPManager.call_tool(
            "job-protocol-mcp", "submit_job", {"input": submit_input}, **submit_kwargs
        )
        lease_task.cancel()
        await asyncio.gather(lease_task, return_exceptions=True)
        submit_data = decode_job_receipt(submit_raw)
        if submit_kwargs and submit_data.get("submission_state") == "not_sent":
            submit_started = False
            raise ValueError(submit_data.get("error") or "内置 Job Protocol 拒绝提交")
        job_id = str(submit_data.get("job_id", "") or "").strip()
        process_id = str(submit_data.get("process_id", "") or "").strip()
        if not job_id or not process_id:
            raise RuntimeError(f"invalid submit_job response: {_stringify_summary(submit_raw)}")

        job_ref = {
            "job_id": job_id,
            "process_id": process_id,
            "run_id": str(submit_input.get("run_id", "") or ""),
            "workdir": str(submit_input.get("workdir", "") or ""),
            "context_file": str((submit_input.get("workspace") or {}).get("context_file", "") or ""),
            "job_token": str(submit_data.get("job_token", "") or ""),
            "request_scope": _job_request_scope(submit_input),
        }
        # A built-in job is never sent to an external service after a config
        # switch. Preserve the original reference for recovery on switch-back.
        if os.environ.get("TCODE_INTERNAL_JOB_PROTOCOL_URL"):
            job_ref["broker"] = "tcode-local"
            if submit_data.get("execution_location") in ("local", "external"):
                workspace_patch["execution_location"] = submit_data["execution_location"]
        else:
            workspace_patch["execution_location"] = "external"
        workspace_patch.update(
            {
                "job_id": job_id,
                "process_id": process_id,
                "submitted_at": str(submit_data.get("submitted_at", "") or ""),
                "started_at": str(submit_data.get("submitted_at", "") or ""),
            }
        )
        await _attach_job_ref(session, task_id, claim_token, job_ref, workspace_patch, scope=scope)

        terminal_states = {
            "completed",
            "failed",
            "timed_out",
            "terminated",
            "cancelled",
            "canceled",
            "error",
            "done",
        }
        final_status_payload: dict[str, Any] = {}
        last_progress_signature = ""

        while True:
            latest = await _get_task(session, task_id, scope)
            if str(latest.get("tracker_status", "") or "").strip().lower() == "cancelled":
                await _terminate_job(job_ref)
                await _cancel(
                    session,
                    task_id,
                    claim_token,
                    result_summary="bridge worker observed tracker cancellation and terminated the job",
                    workspace_patch={"cancelled_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())},
                    scope=scope,
                )
                return

            status_raw = await MCPManager.call_tool(
                "job-protocol-mcp",
                "get_job_status",
                {
                    "input": {
                        "job_id": job_ref["job_id"],
                        "process_id": job_ref["process_id"],
                        "tail_lines": 200,
                        "job_token": job_ref.get("job_token", ""),
                        **dict(job_ref.get("request_scope") or {}),
                    }
                },
            )
            status_data = decode_job_receipt(status_raw)
            if (submit_kwargs
                    and status_data.get("remote_outcome") == "unknown"
                    and status_data.get("job_id") == job_ref["job_id"]):
                from .remote_recovery import remote_outcome_unknown
                await _heartbeat(session, task_id, claim_token, status="running", scope=scope,
                                 workspace_patch={"recovery": remote_outcome_unknown(time.time())})
                return
            if (submit_kwargs
                    and status_data.get("submission_state") == "unknown"
                    and status_data.get("job_id") == job_ref["job_id"]
                    and status_data.get("process_id") == job_ref["process_id"]):
                from .remote_recovery import submission_unknown
                await _heartbeat(session, task_id, claim_token, status="running", scope=scope,
                                 workspace_patch={"recovery": submission_unknown(time.time())})
                return
            current_status = str(status_data.get("status", "") or "").strip().lower()
            heartbeat_workspace_patch: dict[str, Any] = {
                "job_status": current_status,
                "started_at": workspace_patch.get("started_at", ""),
            }
            tool_progress = _extract_tool_progress(status_data)
            if tool_progress:
                progress_signature = json.dumps(
                    tool_progress,
                    ensure_ascii=False,
                    sort_keys=True,
                )
                if progress_signature != last_progress_signature:
                    last_progress_signature = progress_signature
                    heartbeat_workspace_patch["tool_progress"] = {
                        **tool_progress,
                        "observed_at": time.strftime(
                            "%Y-%m-%dT%H:%M:%SZ",
                            time.gmtime(),
                        ),
                    }
            await _heartbeat(
                session,
                task_id,
                claim_token,
                status="running",
                workspace_patch=heartbeat_workspace_patch,
                scope=scope,
            )
            if current_status in terminal_states:
                final_status_payload = status_data
                break
            await asyncio.sleep(_poll_interval())

        final_status = str(final_status_payload.get("status", "") or "").strip().lower()
        finished_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        workspace_patch.update({"completed_at": finished_at})
        if final_status == "completed":
            execution_completed = True
            collect_raw = await MCPManager.call_tool(
                "job-protocol-mcp",
                "collect_job_result",
                {
                    "input": {
                        "job_id": job_ref["job_id"],
                        "artifact_paths": submit_input.get("expected_artifacts", []),
                        "job_token": job_ref.get("job_token", ""),
                        **dict(job_ref.get("request_scope") or {}),
                    }
                },
            )
            if not isinstance(collect_raw, dict) or not collect_raw:
                raise RuntimeError("计算已完成，但 Job Protocol 未返回可用结果")
            collect_data = decode_job_receipt(collect_raw)
            await _complete(
                session,
                task_id,
                claim_token,
                result_summary=_stringify_summary(collect_data),
                workspace_patch=workspace_patch,
                job_ref=job_ref,
                scope=scope,
            )
            return

        if final_status in {"cancelled", "canceled", "terminated"}:
            await _cancel(
                session,
                task_id,
                claim_token,
                result_summary=_stringify_summary(final_status_payload),
                workspace_patch={"cancelled_at": finished_at, **workspace_patch},
                scope=scope,
            )
            return

        await _fail(
            session,
            task_id,
            claim_token,
            error_summary=_stringify_summary(final_status_payload),
            workspace_patch=workspace_patch,
            job_ref=job_ref,
            scope=scope,
        )
    except Exception as exc:
        from tcode_agent.runtime.telemetry import redact_telemetry_text
        detail = redact_telemetry_text(str(exc), limit=600)
        # Keep actionable diagnostics in the service log; do not expose raw inputs/tokens in UI.
        print(f"[bridge-worker] task {task_id} failed at "
              f"{'submit/poll' if submit_started else 'preflight'}: {type(exc).__name__}: {detail}",
              file=sys.stderr, flush=True)
        if not submit_started:
            await _fail(
                session, task_id, claim_token,
                error_summary=f"提交前检查失败，计算请求尚未发送：{detail or type(exc).__name__}",
                workspace_patch={**workspace_patch, "recovery": {"state": "submission_not_sent",
                    "error": detail or type(exc).__name__, "error_type": type(exc).__name__}}, scope=scope,
            )
            return
        # Loss of contact is not evidence of failed computation. Never submit
        # again here; recovery observes the persisted reference after lease expiry.
        try:
            if job_ref:
                await _attach_job_ref(session, task_id, claim_token, job_ref, workspace_patch, scope=scope)
            if execution_completed:
                workspace_patch.update(job_status="completed", transfer_state="retry_wait")
            recovery_error = (
                "计算已完成，结果尚未回传；后台将按原任务核对，不会重新提交。"
                if execution_completed else
                f"提交或状态查询失败：{detail or type(exc).__name__}；等待后台核对，不会自动重新提交。"
            )
            await _heartbeat(session, task_id, claim_token, status="running",
                workspace_patch={**workspace_patch, "recovery": {"state": "retry_wait" if job_ref else "submission_unknown", "error": recovery_error, "error_type": type(exc).__name__}}, scope=scope)
        except Exception:
            # The existing claimed row remains durable even if Tracker is offline.
            pass
    finally:
        lease_task.cancel()
        await asyncio.gather(lease_task, return_exceptions=True)


async def main() -> int:
    return await tracker_worker.run_worker_loop(
        label="bridge-worker", claim=_claim_next, process=_run_task, interval=_poll_interval,
    )


def run():
    from ..maintenance.runtime import running
    with running(os.environ.get("TCODE_WORKDIR"), worker=True):
        _run_owned()


def _run_owned():
    from ..server.managed_job_protocol import WORKER_TOKEN
    # Keep the process-only credential out of downstream header expansion.
    global _local_worker_token
    _local_worker_token = os.environ.pop(WORKER_TOKEN, "")
    if os.environ.get("TCODE_INTERNAL_JOB_PROTOCOL_URL"):
        import threading
        threading.Thread(target=lambda: (sys.stdin.read(), os._exit(0)), daemon=True).start()
    try:
        raise SystemExit(asyncio.run(main()))
    finally:
        try:
            loop = asyncio.new_event_loop()
            loop.run_until_complete(MCPManager.close())
            loop.close()
        except Exception:
            pass


if __name__ == "__main__":
    run()
