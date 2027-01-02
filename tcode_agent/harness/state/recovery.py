"""Match unfinished calls to runtime records and restore their receipts."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, Optional

from ...runtime.task_runtime import TERMINAL_TURN_STATES
from ...types import Message, ToolCall, ToolState
from .journal import TURN_STATE_METADATA_KEY

if TYPE_CHECKING:
    from ..engine import AgentHarnessEngine


def close_interrupted_tool_runtime(
    engine: AgentHarnessEngine,
    tool_call: ToolCall,
    *,
    reason: str,
) -> None:
    """把未返回结果的 Agent Tool Runtime 转为 cancelled，防止前端残留运行中。"""

    try:
        from ...runtime.task_runtime import (
            TaskRuntimeStore,
            task_runtime_id_for_tool_call,
        )

        session_id = str(getattr(engine.agent, "session_id", "") or "").strip()
        call_id = str(getattr(tool_call, "call_id", "") or "").strip()
        if not session_id or not call_id:
            return
        tool_metadata = dict(getattr(tool_call, "metadata", {}) or {})
        skipped = bool(tool_metadata.get("skipped"))
        TaskRuntimeStore.record_event(
            runtime_id=task_runtime_id_for_tool_call(session_id, call_id),
            runtime_kind="agent_tool",
            status="cancelled",
            phase="skipped" if skipped else "interrupted",
            source="guidance" if tool_metadata.get("guidance_ids") else "turn_recovery",
            session_id=session_id,
            title=str(getattr(tool_call, "tool_name", "") or ""),
            external_id=call_id,
            tool_name=str(getattr(tool_call, "tool_name", "") or ""),
            metadata={
                "interrupted": not skipped,
                "skipped": skipped,
                "reason": ("guidance_superseded" if skipped else "guidance_interrupted"),
                "interruption_reason": str(reason or "")[:1200],
                "side_effect_state": str(
                    tool_metadata.get("side_effect_state") or ("none" if skipped else "possible")
                ),
                "guidance_ids": list(tool_metadata.get("guidance_ids") or []),
                "superseded_by_guidance": bool(tool_metadata.get("superseded_by_guidance")),
                "semantic_disposition": str(tool_metadata.get("semantic_disposition") or ""),
            },
            workdir=str(getattr(engine.agent, "workdir", "") or "").strip() or None,
        )
    except Exception:
        return


async def runtime_task_for_tool_snapshot(
    engine: AgentHarnessEngine,
    snapshot: dict[str, Any],
) -> Optional[dict[str, Any]]:
    """Resolve a durable runtime task created by a pending tool call."""

    call_id = str(snapshot.get("call_id", "") or "").strip()
    if not call_id:
        return None
    try:
        from ...runtime import RuntimeTaskManager

        record = RuntimeTaskManager.find_by_invocation(
            call_id,
            session_id=str(getattr(engine.agent, "session_id", "") or ""),
        )
        if record is None:
            return None
        if str(record.get("worker_session_id", "") or "").strip():
            from ...team.coordinator import reconcile_orphaned_worker_runtime_task

            record = await reconcile_orphaned_worker_runtime_task(record)
        return record
    except Exception:
        return None


async def detached_tool_reference(
    engine: AgentHarnessEngine,
    tool_call: ToolCall,
) -> dict[str, Any]:
    """Resolve the durable job or child identity before closing a parent wait."""

    call_id = str(getattr(tool_call, "call_id", "") or "").strip()
    session_id = str(getattr(engine.agent, "session_id", "") or "").strip()
    owner = getattr(engine.agent, "_existing_session", None)
    owner_kwargs = {
        key: str(getattr(owner, key, "") or "").strip()
        for key in ("tenant_id", "user_id", "workspace_id")
        if str(getattr(owner, key, "") or "").strip()
    }
    for attempt in range(21):
        runtime_task = await engine._runtime_task_for_tool_snapshot(engine._tool_call_snapshot(tool_call))
        if runtime_task:
            task_id = str(runtime_task.get("task_id") or runtime_task.get("runtime_id") or "").strip()
            child_session_id = str(
                runtime_task.get("worker_session_id") or runtime_task.get("child_session_id") or ""
            ).strip()
            return {
                **({"runtime_task_id": task_id} if task_id else {}),
                **({"child_session_id": child_session_id} if child_session_id else {}),
            }

        if call_id and session_id:
            try:
                from ...session.manager import SessionManager

                children = await SessionManager.list(
                    parent_id=session_id,
                    **owner_kwargs,
                )
                for child in children:
                    child_metadata = dict(getattr(child, "metadata", {}) or {})
                    scope = child_metadata.get("delegation_scope")
                    if not isinstance(scope, dict):
                        continue
                    if str(scope.get("origin_tool_call_id") or "") != call_id:
                        continue
                    return {"child_session_id": str(getattr(child, "id", "") or "")}
            except Exception:
                pass

        for key in (
            "child_session_id",
            "runtime_task_id",
            "task_id",
            "job_id",
            "external_id",
        ):
            value = str((getattr(tool_call, "metadata", {}) or {}).get(key) or "").strip()
            if value:
                return {("child_session_id" if key == "child_session_id" else "runtime_task_id"): value}
        if attempt < 20:
            await asyncio.sleep(0.05)
    return {"origin_tool_call_id": call_id} if call_id else {}


def append_recovered_runtime_tool_result(
    engine: AgentHarnessEngine,
    tool_call: ToolCall,
    *,
    parent_id: str,
    runtime_task: dict[str, Any],
) -> Message:
    """Close an interrupted call with its persisted task state/result."""

    status = str(runtime_task.get("status", "") or "unknown").strip().lower()
    task_id = str(runtime_task.get("task_id", "") or "").strip()
    terminal_error = status in {"failed", "cancelled", "blocked"}
    summary = str(runtime_task.get("result_summary", "") or "").strip()
    if not summary and terminal_error:
        summary = str(runtime_task.get("last_error", "") or "").strip()
    if not summary:
        if status in {"queued", "running", "reviewing", "revising", "recovering"}:
            summary = (
                f"Delegated runtime task {task_id or '(unknown)'} is still "
                f"{status}; its persisted execution was recovered."
            )
        elif status in {"waiting_for_user", "awaiting_input"}:
            summary = (
                f"Delegated runtime task {task_id or '(unknown)'} is waiting for parent or user input."
            )
        else:
            summary = f"Recovered delegated runtime task {task_id or '(unknown)'} with status {status}."

    tool_call.state = ToolState.ERROR if terminal_error else ToolState.COMPLETED
    tool_call.output = "" if terminal_error else summary
    tool_call.error = summary if terminal_error else None
    tool_call.end_time = engine.agent._current_time()
    metadata = dict(getattr(tool_call, "metadata", {}) or {})
    metadata.update(
        {
            "runtime_recovered": True,
            "runtime_task_id": task_id,
            "runtime_task_status": status,
            "retryable": status
            in {
                "queued",
                "running",
                "reviewing",
                "revising",
                "recovering",
                "waiting_for_user",
                "awaiting_input",
            },
        }
    )
    result_contract = runtime_task.get("result_contract")
    if isinstance(result_contract, dict):
        metadata["subtask_handoff"] = dict(result_contract)
    tool_call.metadata = metadata

    tool_result_msg = Message(
        role="tool",
        content=summary,
        id=engine.agent._generate_id(),
        parent_id=parent_id,
    )
    tool_result_msg.tool_calls = [tool_call]
    engine.agent.messages.append(tool_result_msg)
    engine._append_session_event(
        "tool.result.recovered",
        payload={
            "parent_id": parent_id,
            "tool_result_message_id": tool_result_msg.id,
            "runtime_task_id": task_id,
            "runtime_task_status": status,
            "tool_call": engine._tool_call_snapshot(tool_call),
        },
        metadata={"runtime_recovered": True},
    )
    return tool_result_msg


async def recover_incomplete_turn_if_needed(engine: AgentHarnessEngine) -> None:
    session = await engine._turn_session()
    if session is None:
        return
    active_turn = dict((getattr(session, "metadata", {}) or {}).get(TURN_STATE_METADATA_KEY) or {})
    if not active_turn:
        return

    state = str(active_turn.get("state", "") or "").strip().lower()
    if state in TERMINAL_TURN_STATES:
        await engine._persist_turn_state(
            turn_id=str(active_turn.get("turn_id", "") or ""),
            state=state,
            clear_active=True,
        )
        return

    reason = "Previous turn was interrupted before this tool call produced a recorded result."
    if state in {"assistant_ready", "executing_tool", "tool_result_recorded"} or state.startswith(
        "waiting_"
    ):
        parent_id = str(active_turn.get("assistant_message_id", "") or "")
        for snapshot in engine._missing_tool_call_snapshots(active_turn):
            call_id = str(snapshot.get("call_id", "") or "").strip()
            tool_call = engine._find_tool_call_in_history(call_id)
            if tool_call is None:
                tool_call = engine._tool_call_from_snapshot(snapshot)
            runtime_task = await engine._runtime_task_for_tool_snapshot(snapshot)
            if runtime_task is not None:
                engine._append_recovered_runtime_tool_result(
                    tool_call,
                    parent_id=parent_id,
                    runtime_task=runtime_task,
                )
            else:
                engine._append_interrupted_tool_result(
                    tool_call,
                    parent_id=parent_id,
                    reason=reason,
                )

    await engine._persist_turn_state(
        turn_id=str(active_turn.get("turn_id", "") or ""),
        state="interrupted",
        user_message_id=str(active_turn.get("user_message_id", "") or ""),
        assistant_message_id=str(active_turn.get("assistant_message_id", "") or ""),
        iteration=active_turn.get("iteration"),
        error=f"Recovered incomplete turn from state: {state or 'unknown'}",
        clear_active=True,
    )


def _publish_synthetic(
    engine: AgentHarnessEngine,
    tool_call: ToolCall,
    *,
    parent_id: str,
    reason: str,
    guidance_ids: list[str] | None = None,
) -> Message:
    """Append the receipt before closing its runtime and publishing the checkpoint event."""
    receipt = Message(
        role="tool",
        content=reason,
        id=engine.agent._generate_id(),
        parent_id=parent_id,
        tool_calls=[tool_call],
    )
    engine.agent.messages.append(receipt)
    engine._close_interrupted_tool_runtime(tool_call, reason=reason)
    payload = {
        "reason": reason,
        "parent_id": parent_id,
        "tool_result_message_id": receipt.id,
        "tool_call": engine._tool_call_snapshot(tool_call),
    }
    skipped = tool_call.state == ToolState.SKIPPED
    if skipped:
        payload["guidance_ids"] = list(guidance_ids or [])
    engine._append_session_event(
        "tool.result.synthetic",
        payload=payload,
        metadata={"skipped": True} if skipped else {"interrupted": True},
    )
    return receipt


def append_interrupted_tool_result(
    engine: AgentHarnessEngine,
    tool_call: ToolCall,
    *,
    parent_id: str,
    reason: str,
) -> Message:
    """写入被中断工具的合成结果，并关闭对应的统一运行时记录。"""

    tool_call.state = ToolState.INTERRUPTED
    tool_call.error = None
    tool_call.output = ""
    tool_call.end_time = engine.agent._current_time()
    metadata = dict(getattr(tool_call, "metadata", {}) or {})
    metadata.update(
        {
            "synthetic": True,
            "interrupted": True,
            "side_effect_state": str(metadata.get("side_effect_state") or "possible"),
        }
    )
    if metadata.get("guidance_ids") or metadata.get("interrupt_requested"):
        metadata.update(
            {
                "superseded_by_guidance": True,
                "semantic_disposition": "superseded_neutral",
            }
        )
    tool_call.metadata = metadata

    return _publish_synthetic(engine, tool_call, parent_id=parent_id, reason=reason)


def append_skipped_tool_result(
    engine: AgentHarnessEngine,
    tool_call: ToolCall,
    *,
    parent_id: str,
    guidance_ids: list[str],
    boundary_reason: str = "",
    boundary_kind: str = "computer_verification_boundary",
) -> Message:
    reason = boundary_reason or "Skipped because newer user guidance superseded this unstarted tool call."
    tool_call.state = ToolState.SKIPPED
    tool_call.output = ""
    tool_call.error = None
    tool_call.end_time = engine.agent._current_time()
    metadata = dict(getattr(tool_call, "metadata", {}) or {})
    metadata.update(
        {
            "synthetic": True,
            "skipped": True,
            "reason": "superseded_by_guidance",
            "guidance_ids": list(guidance_ids),
            "superseded_by_guidance": True,
            "semantic_disposition": "superseded_neutral",
        }
    )
    tool_call.metadata = metadata
    if boundary_reason:
        for key in ("guidance_ids", "superseded_by_guidance", "semantic_disposition"):
            metadata.pop(key, None)
        metadata.update({"reason": boundary_kind, "execution_skipped": True})
    return _publish_synthetic(
        engine,
        tool_call,
        parent_id=parent_id,
        reason=reason,
        guidance_ids=guidance_ids,
    )
