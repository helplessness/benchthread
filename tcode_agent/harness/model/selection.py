"""Select a bounded transcript and capture pressure checkpoints without mutating saved history."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ...checkpoint.manager import CheckpointManager
from ...checkpoint.milestone import save_milestone_checkpoint
from ...context.budget import instruction_ledger, token_estimate
from ...context.builder import (
    ModelContextAssembly,
    ModelContextBuilder,
    UserDirectiveBudgetExceeded,
)
from ...providers.base import ToolDefinition
from ...types import Message

if TYPE_CHECKING:
    from ...context.compression.contracts import Policy
    from ...context.compression.service import CompressionService
    from ..prompt_builder import AgentPromptBuilder
    from .system_prompt import SystemPrompt


@dataclass(slots=True)
class SelectedHistory:
    """Keep request-only context separate from the durable message list."""

    assembly: ModelContextAssembly
    restoration: str
    subtask: str
    acceptance: str
    latest_user: Message | None


def scheduled_observation_start(agent, messages: list[Message]) -> int | None:
    """Limit model input, never the saved transcript, to this periodic check."""
    session = getattr(agent, "_existing_session", None)
    if not (getattr(session, "metadata", None) or {}).get("scheduled_task_session"):
        return None
    for index in range(len(messages) - 1, -1, -1):
        msg = messages[index]
        if msg.role == "user" and not (msg.metadata or {}).get("internal"):
            return index if (msg.metadata or {}).get("scheduled_observation") else None
    return None


async def _transcript(
    builder: AgentPromptBuilder, session_id: str, workdir: str | None
) -> tuple[list[Message], Any]:
    durable_messages = list(getattr(builder.agent, "messages", []) or [])
    observation_start = scheduled_observation_start(builder.agent, durable_messages)
    if observation_start is not None:
        # Prior tool results and checkpoints can masquerade as today's
        # observation. The scheduler owns the comparison across runs.
        durable_messages = durable_messages[observation_start:]
        checkpoint = None
    else:
        try:
            checkpoint = await asyncio.to_thread(
                CheckpointManager.load,
                session_id,
                workdir=workdir,
            )
            metadata = getattr(getattr(builder.agent, "_existing_session", None), "metadata", {}) or {}
            if checkpoint and int(checkpoint.metadata.get("context_generation") or 0) != int(metadata.get("context_generation") or 0):
                checkpoint = None
        except Exception:
            # Context projection is an optimization; an unavailable checkpoint
            # directory must not prevent the underlying model call.
            checkpoint = None
    return durable_messages, checkpoint


def _compression(
    builder: AgentPromptBuilder,
    session_id: str,
    workdir: str | None,
    compression_policy: Policy,
    tools: list[ToolDefinition],
) -> CompressionService | None:
    from ...context.compression.contracts import Owner
    from ...context.compression.service import CompressionService

    compression = None
    # A capsule must never be shown when the agent cannot call its reader.
    if compression_policy.mode == "shadow" or (
        compression_policy.mode == "enforce"
        and any(getattr(t, "name", "") == "context_expand" for t in tools or [])
    ):
        existing_session = getattr(builder.agent, "_existing_session", None)
        owner = Owner(
            *(
                str(getattr(existing_session, k, "") or "")
                for k in ("tenant_id", "user_id", "workspace_id")
            ),
            session_id,
        )
        try:
            owner.key()
            compression = CompressionService(
                workdir, owner, compression_policy, max_chars=builder._tool_result_prompt_chars()
            )
        except ValueError:
            pass
    return compression


async def _build_history(
    context_builder: ModelContextBuilder,
    durable_messages: list[Message],
    checkpoint: Any,
    fixed_context_chars: int,
) -> ModelContextAssembly:
    try:
        context_assembly = await asyncio.to_thread(
            context_builder.build,
            durable_messages,
            checkpoint=checkpoint,
            additional_chars=fixed_context_chars,
        )
    except UserDirectiveBudgetExceeded:
        raise
    except Exception as exc:
        # Fail open to the former full-history behavior. Provider limits
        # still apply, but context assembly itself never becomes an outage.
        ledger = (instruction_ledger(durable_messages)
                  if any(getattr(m, "summary", False) for m in durable_messages) else "")
        estimated_tokens = (context_builder.estimate_tokens(durable_messages)
                            + token_estimate(ledger) + fixed_context_chars // 4)
        context_assembly = ModelContextAssembly(
            messages=durable_messages,
            checkpoint_context=ledger,
            triggered=False,
            trigger_reasons=[f"assembly_error:{type(exc).__name__}"],
            original_message_count=len(durable_messages),
            selected_message_count=len(durable_messages),
            original_estimated_tokens=estimated_tokens,
            selected_estimated_tokens=estimated_tokens,
            source_message_ids=[str(getattr(message, "id", "") or "") for message in durable_messages],
        )
    return context_assembly


async def _attach_milestone(
    builder: AgentPromptBuilder,
    context_builder: ModelContextBuilder,
    context_assembly: ModelContextAssembly,
    durable_messages: list[Message],
    *,
    session_id: str,
    workdir: str | None,
    fixed_context_chars: int,
) -> ModelContextAssembly:
    try:
        existing_session = getattr(builder.agent, "_existing_session", None)
        checkpoint = await asyncio.to_thread(
            save_milestone_checkpoint,
            session_id=session_id,
            messages=durable_messages,
            workdir=workdir,
            session_metadata=(
                dict(getattr(existing_session, "metadata", {}) or {})
                if existing_session is not None
                else {}
            ),
            contract=getattr(builder.agent, "_active_outcome_contract", None),
            milestone="context_pressure",
            agent_name=str(getattr(getattr(builder.agent, "agent_info", None), "name", "") or ""),
            title=str(getattr(existing_session, "title", "") or "") if existing_session is not None else "",
        )
        context_assembly = await asyncio.to_thread(
            context_builder.attach_checkpoint,
            context_assembly,
            durable_messages,
            checkpoint=checkpoint,
            additional_chars=fixed_context_chars,
        )
    except UserDirectiveBudgetExceeded:
        raise
    except Exception as exc:
        print(f"[ContextBuilder] checkpoint capture failed: {exc}")
    return context_assembly


async def _record_selection(
    builder: AgentPromptBuilder,
    context_assembly: ModelContextAssembly,
    compression: CompressionService | None,
    session_id: str,
    workdir: str | None,
) -> None:
    builder.agent._last_context_assembly = context_assembly.telemetry()
    if compression is not None:
        builder.agent._last_context_assembly["compression"] = compression.metrics
        if compression.metrics:
            try:
                from ...session.events import SessionEventStore

                await asyncio.to_thread(
                    SessionEventStore.append,
                    session_id=session_id,
                    event_type="context.compression",
                    workdir=workdir,
                    owner={
                        k: getattr(compression.owner, k) for k in ("tenant_id", "user_id", "workspace_id")
                    },
                    payload={
                        "schema": "tcode.context-compression/v1",
                        "measurements": compression.metrics[-64:],
                    },
                )
            except Exception:
                pass  # Observability never changes Provider execution.
    if context_assembly.triggered:
        emitter = getattr(builder.agent, "_agent_event_emitter", None)
        if callable(emitter):
            try:
                emitted = emitter(
                    {
                        "kind": "model_context_assembly",
                        "status": "completed",
                        "session_id": str(getattr(builder.agent, "session_id", "") or ""),
                        **context_assembly.telemetry(),
                    }
                )
                if hasattr(emitted, "__await__"):
                    await emitted
            except Exception:
                pass


async def select(
    builder: AgentPromptBuilder, prompt: SystemPrompt, compression_policy: Policy
) -> SelectedHistory:
    from ...runtime.async_resume import resume_context_json

    session_id = str(getattr(builder.agent, "session_id", "") or "")
    workdir = str(getattr(builder.agent, "workdir", "") or "") or None
    durable_messages, checkpoint = await _transcript(builder, session_id, workdir)
    compression = _compression(builder, session_id, workdir, compression_policy, prompt.tools)
    context_builder = ModelContextBuilder(compression=compression)
    from ...session.compaction import CompactionConfig
    config = CompactionConfig.from_env()
    window = config.context_limit(getattr(builder.agent, "provider", None))
    usable = config.input_budget(window)
    policy = context_builder.policy
    policy.activation_tokens = min(policy.activation_tokens, config.threshold(window))
    intent = getattr(builder.agent, "_computer_task_intent", None)
    if isinstance(intent, dict) and intent.get("turn_id"):
        saved_goal = (getattr(checkpoint, "state_snapshot", None) or {}).get("goal") or {}
        builder._desktop_directives = (
            intent["turn_id"],
            (saved_goal.get("user_directives") or []) if isinstance(saved_goal, dict) else [],
        )
    latest_user = next((m for m in reversed(durable_messages) if m.role == "user"), None)
    acceptance_hint = builder._turn_acceptance_hint(latest_user)
    restoration_context = resume_context_json()
    continuation = prompt.continuation
    subtask_context = (
        "子任务恢复数据：\n"
        + json.dumps(
            {"tasks": continuation["tasks"], "omitted": continuation["omitted"]}, ensure_ascii=False
        )
        if continuation
        else ""
    )
    fixed_context_chars = builder._estimate_tool_chars(prompt.tools) + 4 * sum(
        token_estimate(text) for text in (prompt.content, restoration_context, subtask_context, acceptance_hint)
    )
    # A large tool catalog can use most of a small window. Allow a minimal
    # history by borrowing from the soft reserve, while counting fixed costs
    # in full and retaining space for the response.
    if fixed_context_chars // 4 > usable - 2_000:
        output_floor = min(1_024, window - usable)
        usable = min(window - output_floor, fixed_context_chars // 4 + 2_000)
    policy.target_tokens = min(policy.target_tokens, usable)
    policy.input_limit = usable
    try:
        assembly = await _build_history(context_builder, durable_messages, checkpoint, fixed_context_chars)
    except UserDirectiveBudgetExceeded:
        if fixed_context_chars // 4 + 500 >= usable:
            from ...providers.subscriptions import LOCAL
            if getattr(getattr(builder.agent, "provider", None), "provider_id", None) in LOCAL:
                raise UserDirectiveBudgetExceeded(
                    f"本机模型当前可用窗口为 {window:,} 个令牌，平台指令与工具已占用约 "
                    f"{fixed_context_chars // 4:,} 个令牌，无法完整保留任务要求。请在客户端增大上下文后"
                    "重新授权，或在「订阅与模型」选择窗口更大的模型。"
                ) from None
        # The normal latency target is softer than the model's input window.
        # Only relax it for mandatory instructions within the usable window.
        if policy.target_tokens >= usable:
            raise
        policy.target_tokens = usable
        assembly = await _build_history(context_builder, durable_messages, checkpoint, fixed_context_chars)
    if assembly.triggered:
        assembly = await _attach_milestone(
            builder,
            context_builder,
            assembly,
            durable_messages,
            session_id=session_id,
            workdir=workdir,
            fixed_context_chars=fixed_context_chars,
        )
    await _record_selection(builder, assembly, compression, session_id, workdir)
    return SelectedHistory(assembly, restoration_context, subtask_context, acceptance_hint, latest_user)
