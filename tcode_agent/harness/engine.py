"""Agent 运行主循环。

这层只负责一轮对话如何推进，不关心具体工具细节。
"""

from __future__ import annotations

import asyncio
import os
import time
from contextlib import aclosing, suppress
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, AsyncIterator, Optional

from ..learning import LearningManager
from ..presentation import collect_presented_image_blocks, normalize_content_blocks
from ..runtime.asset_history import record_asset_turn
from ..runtime.computer import computer_operation, is_computer_tool  # noqa: F401
from ..runtime.task_runtime import TERMINAL_TURN_STATES
from ..tools.capabilities import get_tool_capability
from ..types import Message, ToolCall, ToolResult, ToolState
from ..types import Usage  # noqa: F401
from .core import budget, revisions
from .events import presentation, progress
from .events import research as research_events
from .model import invocation
from .model.response import UNEXECUTED_TOOL_TEXT  # noqa: F401
from .state import journal
from .state import recovery as turn_recovery
from .state import snapshot as tool_snapshot
from .state.journal import TURN_STATE_METADATA_KEY
from .tools import execution, loop_guard, terminal_summary
from .turn import bootstrap, completion, interrupted, lifecycle, recording, verification
from .turn import delivery as turn_delivery
from .turn import guidance as turn_guidance
from .turn.policy import _workflow_stage_uses_its_own_validation
from .turn_driver import TurnDriver

# 保留原模块的导入路径，供已有适配器和插件使用。
from ..providers.base import ModelOutputBudgetError, ProviderConnectionError, ProviderRequestError  # noqa: F401
from ..runtime.computer import ComputerCycleTimer  # noqa: F401
from ..session.usage import normalize_usage  # noqa: F401
from .gui_recovery import GuiRounds  # noqa: F401
from .state.journal import LAST_TURN_METADATA_KEY  # noqa: F401
from .turn.policy import (  # noqa: F401
    _ACCEPTED_WORK_HINT,
    _GOAL_LOCAL_METHODS,
    _PREPARATION_TOOLS,
    _PUBLIC_QUEUE_RECEIPT,
    _SOURCE_READS,
    _completed_workflow_report,
    _evidence_read_names,
    _goal_allows_workspace_search,
    _goal_alternative_tools,
    _goal_method_boundary,
    _goal_method_failed,
    _goal_method_family,
    _model_output_budget_partial,
    _observe_computer_action_progress,
    _observe_read_progress,
    _ordinary_queue_receipt,
    _workflow_stage_min_iterations,
)

if TYPE_CHECKING:
    from ..guard.outcome_guard import OutcomeValidationResult
    from ..task.outcome_contract import OutcomeContract


async def _turn_io(operation, *args, **kwargs):
    """Wait off-loop for the journal lock, including when a member is cancelled."""
    task = asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.shield(task)
        if not task.cancelled():
            task.exception()
        raise


class AgentHarnessEngine:
    """承载唯一 Turn 状态机，并由 TurnDriver 投影同步与流式入口。"""

    def __init__(self, agent: Any):
        """初始化单个 Agent 的 turn loop。

        参数:
            agent: 提供会话、工作目录、模型与工具执行能力的 Agent。
        """

        self.agent = agent
        self._direct_tool_retries: tuple[str | int, loop_guard.RetryState] | None = None
        self._reflection_task: asyncio.Task | None = None

    async def drain_reflection(self) -> None:
        """A later turn and shutdown must not race this session's optional write."""
        task = self._reflection_task
        if task is not None:
            await asyncio.shield(task)
            if self._reflection_task is task:
                self._reflection_task = None

    def _defer_image_reflection(self, user_message: str, final_message: Message, messages: list[Message]) -> None:
        # Do not retain the live agent, its provider, full session or editable history.
        from ..learning.observations import owner_of
        from ..maintenance.runtime import background_allowed

        if not background_allowed():
            return
        agent = self.agent
        snapshot = SimpleNamespace(
            session_id=agent.session_id, workdir=agent.workdir,
            agent_info=SimpleNamespace(name=agent.agent_info.name, mode=agent.agent_info.mode),
            _shared_memory_key=getattr(agent, "_shared_memory_key", ""),
            _existing_session=SimpleNamespace(**owner_of(agent._existing_session)),
        )
        final, transcript = deepcopy((final_message, messages))

        async def capture():
            try:
                if background_allowed():
                    await _turn_io(LearningManager.capture_turn, agent=snapshot,
                                   user_message=user_message, final_message=final, turn_messages=transcript)
            except Exception as exc:
                print(f"[LEARNING] background capture failed: {type(exc).__name__}")

        self._reflection_task = asyncio.create_task(capture())

    @staticmethod
    def _attach_presented_content_blocks(
        final_message: Message,
        turn_messages: list[Message],
    ) -> None:
        final_message.content_blocks = normalize_content_blocks(
            [
                *list(getattr(final_message, "content_blocks", []) or []),
                *collect_presented_image_blocks(turn_messages),
            ]
        )

    def _recommended_skill_preload_timeout_seconds(self) -> float:
        return budget.recommended_skill_preload_timeout_seconds()

    def _tool_definitions_timeout_seconds(self) -> float:
        return budget.tool_definitions_timeout_seconds()

    def _session_persistence_timeout_seconds(self) -> float:
        return budget.session_persistence_timeout_seconds()

    def _tool_heartbeat_interval_seconds(self) -> float:
        return budget.tool_heartbeat_interval_seconds()

    @staticmethod
    def _guidance_batch_window_seconds() -> float:
        return budget.guidance_batch_window_seconds()

    @staticmethod
    def _guidance_model_cancel_timeout_seconds() -> float:
        return budget.guidance_model_cancel_timeout_seconds()

    def _format_elapsed(self, seconds: float) -> str:
        return presentation.format_elapsed(seconds)

    def _llm_call_timeout_seconds(self, *, iteration: int) -> float:
        return invocation.timeout_seconds(self.agent.provider, iteration=iteration)

    async def _emit_llm_progress(self, status: str, *, iteration: int) -> None:
        await progress.emit_llm_progress(self.agent, status, iteration=iteration)

    async def _emit_model_output_event(
        self,
        *,
        status: str,
        iteration: int,
        message_id: str,
        delta: str = "",
        content: str = "",
        presentation: str = "model_output",
    ) -> None:
        await progress.emit_model_output_event(
            self.agent, status=status, iteration=iteration, message_id=message_id,
            delta=delta, content=content, presentation=presentation,
        )

    def _tool_call_names_preview(self, tool_calls: list[Any], *, limit: int = 4) -> str:
        return presentation.tool_call_names_preview(tool_calls, limit=limit)

    @staticmethod
    def _short_public_text(value: Any, *, limit: int = 72) -> str:
        return presentation.short_public_text(value, limit=limit)

    @classmethod
    def _first_public_arg(
        cls,
        arguments: dict[str, Any],
        *keys: str,
        limit: int = 72,
    ) -> str:
        for key in keys:
            value = arguments.get(key)
            if value:
                return cls._short_public_text(value, limit=limit)
        return ""

    def _request_focus_label(self, user_message: str) -> str:
        return presentation.request_focus_label(user_message)

    def _turn_start_process_message(self, user_message: str = "") -> str:
        return presentation.turn_start_process_message(self._request_focus_label(user_message))

    def _preparing_process_message(self) -> str:
        return presentation.preparing_process_message()

    def _tool_preparation_process_message(self) -> str:
        return presentation.tool_preparation_process_message()

    def _model_wait_process_message(self, *, tool_count: int) -> str:
        return presentation.model_wait_process_message(tool_count=tool_count)

    def _tool_selection_process_message(self, tool_calls: list[Any]) -> str:
        return presentation.tool_selection_process_message(
            len(tool_calls), self._tool_call_names_preview(tool_calls),
        )

    def _final_response_process_message(self) -> str:
        return presentation.final_response_process_message()

    def _tool_progress_process_message(
        self,
        tool_call: ToolCall,
        *,
        elapsed_seconds: float,
    ) -> str:
        return presentation.tool_progress_process_message(tool_call, elapsed=self._format_elapsed(elapsed_seconds))

    async def _execute_tool_with_heartbeat(
        self,
        tool_call: ToolCall,
        *,
        iteration: int,
    ) -> ToolResult:
        return await execution.run(self, tool_call, capability_for=get_tool_capability)

    def _collect_public_result_paths(self, value: Any, *, depth: int = 0) -> list[str]:
        return presentation.collect_public_result_paths(value, depth=depth)

    def _result_public_artifact(self, result: ToolResult, output_text: str) -> str:
        return presentation.result_public_artifact(result, output_text)

    def _result_public_count(self, result: ToolResult, output_text: str) -> str:
        return presentation.result_public_count(result, output_text)

    def _tool_result_process_message(
        self,
        tool_call: ToolCall,
        result: ToolResult,
        *,
        failed: bool,
    ) -> str:
        return presentation.tool_result_process_message(tool_call, result, failed=failed)

    async def _emit_outcome_progress(
        self,
        status: str,
        *,
        validation: Optional[dict[str, Any]] = None,
        repair_attempt: int = 0,
    ) -> None:
        await progress.emit_outcome_progress(
            self.agent, status, validation=validation, repair_attempt=repair_attempt,
        )

    async def _validate_outcome_candidate(
        self,
        content: str,
        *,
        contract: Any,
        turn_start_index: int,
        repair_attempt: int,
        terminal_blocked: bool = False,
    ) -> Any:
        from ..guard import deterministic_verifier_enabled, outcome_guard_enabled, validate_outcome
        from ..guard.outcome_guard import OutcomeValidationResult
        from ..runtime.proof_pack import proof_pack_enabled

        from ..server.auth import session_result_verification_settings

        session = await self._turn_session()
        settings = await session_result_verification_settings(session)
        if not settings["enabled"]:
            from ..guard.outcome_guard import disabled_outcome_validation

            validation = disabled_outcome_validation()
            self.agent._last_outcome_status = validation.verdict
            self.agent._last_outcome_validation = validation.to_dict()
            self.agent._last_outcome_contract = contract.to_dict()
            return validation

        plan = getattr(self.agent, "_active_outcome_plan", None)
        is_async_continuation = str(getattr(plan, "reason_code", "") or "") == "async_result_continuation"
        async_receipt = dict(getattr(self.agent, "_active_async_completion_receipt", {}) or {})
        if is_async_continuation:
            validation = verification.continuation_result(contract, async_receipt)
            from ..guard.outcome_guard import advisory_outcome_validation

            advisory_outcome_validation(validation, settings["mode"])
            payload = validation.to_dict()
            self.agent._last_outcome_status = validation.verdict
            self.agent._last_outcome_validation = payload
            self.agent._last_outcome_contract = contract.to_dict()
            return validation

        if _workflow_stage_uses_its_own_validation(self.agent):
            # The Workflow executor validates the response and committed
            # artifacts immediately after this turn.  Do not insert a second,
            # model-based completion judge between the worker and that
            # authoritative validation boundary.
            self.agent._last_outcome_status = ""
            self.agent._last_outcome_validation = {}
            return OutcomeValidationResult(verdict="pass", validator="disabled")

        guard_is_enabled = outcome_guard_enabled()
        pack_is_enabled = proof_pack_enabled()
        if not guard_is_enabled and not pack_is_enabled:
            return OutcomeValidationResult(verdict="pass", validator="disabled")

        ledger, turn_messages, ordinary_review = verification.collect_evidence(
            self,
            contract,
            turn_start_index,
            session,
            async_receipt,
        )
        enforce_v2 = deterministic_verifier_enabled()
        if guard_is_enabled:
            await self._emit_outcome_progress(
                "running",
                repair_attempt=repair_attempt,
            )
            await _turn_io(
                self._append_session_event,
                "outcome.goal.verification_requested",
                payload={
                    "contract_id": contract.contract_id,
                    "goal_id": contract.goal_id,
                    "repair_attempt": repair_attempt,
                },
            )
            if ordinary_review and not terminal_blocked and getattr(self.agent, "_improvement", None):
                from ..learning.review import prepare

                await prepare(
                    self.agent._improvement, session, ledger, turn_messages, content, contract, settings
                )
            validation = await validate_outcome(
                content,
                contract,
                ledger,
                provider=self.agent.provider,
                schema_validator=self.agent._validate_json_schema_text,
                workspace_root=str(getattr(self.agent, "workdir", "") or ""),
                enforce_v2=enforce_v2,
                verification_mode=settings["mode"],
                usage_session=await self._turn_session(),
            )
        else:
            validation = verification.observe_only(self, content, contract, ledger, enforce_v2)
        if guard_is_enabled:
            verification.apply_limits(
                self,
                validation,
                contract,
                turn_start_index,
                terminal_blocked=terminal_blocked,
                repair_attempt=repair_attempt,
                mode=settings["mode"],
            )
        payload = validation.to_dict()
        payload["repair_attempt"] = repair_attempt
        if pack_is_enabled:
            proof_payload = self._store_proof_pack(
                content=content,
                contract=contract,
                validation=validation,
                ledger=ledger,
            )
            payload["proof_pack"] = proof_payload
        self.agent._last_outcome_status = validation.verdict
        self.agent._last_outcome_validation = payload
        self.agent._last_outcome_contract = contract.to_dict()
        events = verification.validation_events(
            contract,
            validation,
            payload,
            ledger,
            repair_attempt=repair_attempt,
            guard_is_enabled=guard_is_enabled,
        )
        await _turn_io(self._append_session_events, events, session=session)
        if guard_is_enabled:
            await self._emit_outcome_progress(
                validation.verdict,
                validation=payload,
                repair_attempt=repair_attempt,
            )
        return validation

    def _store_proof_pack(
        self,
        *,
        content: str,
        contract: Any,
        validation: Any,
        ledger: Any,
    ) -> dict[str, Any]:
        """Build one redacted Proof Pack projection and append its canonical event."""
        return verification.store_proof_pack(
            self, content=content, contract=contract, validation=validation, ledger=ledger
        )

    @staticmethod
    def _outcome_repair_prompt(
        contract: Any, validation: Any, *, applied_guidance: tuple[str, ...] = ()
    ) -> str:
        return verification.outcome_repair_prompt(contract, validation, applied_guidance=applied_guidance)

    def _local_report_repair_paths(self, turn_start_index: int) -> dict[str, set[str]]:
        return verification.local_report_repair_paths(self, turn_start_index)

    @staticmethod
    def _repair_protocol_fallback(content: str, previous_candidate: str) -> Optional[str]:
        return verification.repair_protocol_fallback(content, previous_candidate)

    def _local_report_repair_path(self, raw: str) -> Optional[Path]:
        return verification.local_report_repair_path(self, raw)

    def _report_repair_calls_allowed(self, calls, paths, remaining: int, *, pending_reads=None, written=None) -> bool:
        return verification.report_repair_calls_allowed(
            self,
            calls,
            paths,
            remaining,
            pending_reads=pending_reads,
            written=written,
        )

    def _report_repair_readback(self, turn_start_index: int) -> set[str]:
        return verification.report_repair_readback(self, turn_start_index)

    async def _call_llm_with_timeout(
        self,
        tools: list[Any],
        *,
        iteration: int,
    ) -> tuple[str, Optional[list[dict]], Any]:
        return await invocation.call_with_timeout(self, tools, iteration=iteration)

    async def _call_llm_with_guidance_race(
        self,
        tools: list[Any],
        *,
        iteration: int,
        turn_id: str,
        stream_message_id: str,
    ) -> tuple[Optional[tuple[str, Optional[list[dict]], Any]], list[Any]]:
        return await invocation.call_with_guidance(
            self, tools, iteration=iteration, turn_id=turn_id, stream_message_id=stream_message_id,
        )

    @staticmethod
    def _is_llm_timeout_error(exc: BaseException) -> bool:
        text = str(exc or "").strip().lower()
        return isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or (
            "llm" in text and ("timed out" in text or "timeout" in text)
        )

    @staticmethod
    def _unwrap_task_result(content: str) -> str:
        return interrupted.unwrap_task_result(content)

    def _latest_successful_task_result(self, *, turn_start_index: int) -> str:
        return interrupted.latest_successful_task_result(self, turn_start_index=turn_start_index)

    def _latest_successful_tool_checkpoint(self, *, turn_start_index: int) -> str:
        return interrupted.latest_successful_tool_checkpoint(self, turn_start_index=turn_start_index)

    def _task_result_timeout_fallback_block_reason(self, *, turn_start_index: int) -> str:
        return interrupted.task_result_timeout_fallback_block_reason(
            self, turn_start_index=turn_start_index
        )

    def _contract_compatible_timeout_fallback(
        self,
        *,
        content: str,
        source: str,
        error: BaseException,
        contract: Any,
    ) -> tuple[str, Any]:
        """Return a recoverable partial result without violating the output contract.

        Plain-message contracts can use the completed tool/task result directly. For a
        JSON-only contract without a formal schema, preserve that result in a generic
        partial-result envelope. A declared JSON schema remains authoritative: if the
        envelope does not validate, the caller must fail instead of inventing fields.
        """
        return interrupted.contract_compatible_timeout_fallback(
            self, content=content, source=source, error=error, contract=contract
        )

    async def _finalize_from_task_result_after_llm_timeout(
        self,
        *,
        user_message: str,
        turn_start_index: int,
        turn_id: str,
        user_message_id: str,
        parent_id: str,
        error: BaseException,
        contract: Any = None,
    ) -> Optional[Message]:
        return await interrupted.finalize_from_task_result_after_llm_timeout(
            self,
            user_message=user_message,
            turn_start_index=turn_start_index,
            turn_id=turn_id,
            user_message_id=user_message_id,
            parent_id=parent_id,
            error=error,
            contract=contract,
        )

    def _can_deliver_interrupted_turn(self, contract: Any) -> bool:
        return interrupted.can_deliver_interrupted_turn(self, contract)

    async def _deliver_interrupted_turn(
        self, *, user_message: str, user_msg: Message, turn_id: str, turn_start_index: int,
        contract: Any, reason: str, stage: str, draft: Message | None = None, skipped: int = 0,
        error: BaseException | None = None, pending_check: str = "",
    ) -> Message:
        return await interrupted.deliver_interrupted_turn(
            self,
            user_message=user_message,
            user_msg=user_msg,
            turn_id=turn_id,
            turn_start_index=turn_start_index,
            contract=contract,
            reason=reason,
            stage=stage,
            draft=draft,
            skipped=skipped,
            error=error,
            pending_check=pending_check,
        )

    def _max_tool_calls_per_turn(self) -> int:
        return budget.max_tool_calls_per_turn(self.agent.agent_info)

    def _max_consecutive_tool_failures(self) -> int:
        return budget.max_consecutive_tool_failures()

    async def _safe_preload_recommended_skill(self, *, parent_msg_id: str) -> Optional[Message]:
        """对推荐技能预加载加超时护栏，避免首包前被慢路径阻塞。"""
        timeout_seconds = self._recommended_skill_preload_timeout_seconds()
        try:
            return await asyncio.wait_for(
                self.agent._maybe_preload_recommended_skill(parent_msg_id=parent_msg_id),
                timeout=timeout_seconds,
            )
        except asyncio.TimeoutError:
            print(
                f"[Agent] Recommended skill preload timed out after {timeout_seconds:.1f}s; continue without preload"
            )
            return None
        except Exception as exc:
            print(f"[Agent] Recommended skill preload failed: {exc}")
            return None

    async def _safe_get_tool_definitions(self) -> list[Any]:
        """在超时护栏内构建本轮唯一模型工具定义列表。

        返回:
            成功时返回工具定义列表；失败时保留已构建且仍准入的本地核心工具。
        """

        await self._emit_llm_progress("preparing_tools", iteration=0)
        timeout_seconds = self._tool_definitions_timeout_seconds()
        try:
            return await asyncio.wait_for(
                self.agent._get_tool_definitions(),
                timeout=timeout_seconds,
            )
        except asyncio.TimeoutError:
            print(
                f"[Agent] Tool definitions timed out after {timeout_seconds:.1f}s; using local fallback"
            )
        except Exception as exc:
            print(f"[Agent] Tool definitions failed: {exc}")
        core = {"capability_catalog", "knowledge_search", "read", "glob", "grep", "inspect_file", "question", "task_wait", "process", "relay_to_main"}
        if getattr(self.agent, "_needs_image_reader", lambda: False)():
            core.add("look_at")
        from ..tools.builtin.goal_checkpoint import goal_checkpoint_active
        if goal_checkpoint_active.get():
            core.add("goal_checkpoint")
        getter = getattr(self.agent, "_discoverable_tool_definitions", None)
        tools = []
        if callable(getter):
            try:
                tools = [tool for tool in getter() if tool.name in core]
            except Exception as exc:
                print(f"[Agent] Cached tool fallback failed: {type(exc).__name__}")
        if not tools:
            fallback = getattr(self.agent, "_get_core_tool_definitions", None)
            if callable(fallback):
                try:
                    tools = await asyncio.wait_for(fallback(), timeout=2.0)
                except Exception:
                    tools = []
        self.agent._last_tool_routing = {"selected_tools": [tool.name for tool in tools],
                                         "reason": "definition_loading_failed_local_fallback"}
        self.agent.messages.append(Message(
            role="system", content="[TOOL_DISCOVERY_DEGRADED] Tool loading failed. Only the listed local tools are available; do not claim unavailable actions were executed.",
            id=self.agent._generate_id(),
        ))
        return tools

    def _tool_call_fingerprint(self, tool_call: Any) -> str:
        return loop_guard.tool_call_fingerprint(tool_call)

    def _tool_call_failed(self, tool_call: Any) -> bool:
        return loop_guard.tool_call_failed(tool_call)

    def _matching_failed_tool_calls(
        self,
        tool_call: ToolCall,
        *,
        turn_start_index: int,
    ) -> list[ToolCall]:
        return loop_guard.matching_failed_tool_calls(
            tool_call,
            messages=(getattr(self.agent, "messages", None) or [])[turn_start_index:],
            workdir=getattr(self.agent, "workdir", None),
            fingerprint_of=self._tool_call_fingerprint,
            failed=self._tool_call_failed,
        )

    def _computer_observed_after_failure(
        self,
        failure: ToolCall,
        *,
        turn_start_index: int,
    ) -> bool:
        return loop_guard.computer_observed_after_failure(
            failure,
            messages=(getattr(self.agent, "messages", None) or [])[turn_start_index:],
            failed=self._tool_call_failed,
        )

    def _tool_trace_for_review(self, *, turn_start_index: int) -> list[str]:
        return loop_guard.tool_trace_for_review(self.agent.messages[turn_start_index:])

    def _apply_synthetic_tool_result(
        self,
        tool_call: ToolCall,
        result: ToolResult,
    ) -> ToolResult:
        tool_call.state = (
            ToolState.ERROR
            if str(result.error or "").strip()
            else ToolState.COMPLETED
        )
        tool_call.output = result.output
        tool_call.error = result.error
        tool_call.metadata = dict(result.metadata or {})
        now = self.agent._current_time()
        if tool_call.start_time is None:
            tool_call.start_time = now
        tool_call.end_time = now
        return result

    def _goal_checkpoint_chat_delivery(
        self, report: Message, tool_call: ToolCall, result: ToolResult, *, user_message_id: str,
    ) -> Message | None:
        return terminal_summary.goal_checkpoint_chat_delivery(
            self, report, tool_call, result, user_message_id=user_message_id
        )

    def _build_terminal_turn_response(self, result: ToolResult) -> str:
        """Public terminal message; diagnostic details stay in tool records."""
        return terminal_summary.build_terminal_turn_response(self, result)

    def _build_terminal_turn_diagnostic(self, result: ToolResult) -> str:
        return terminal_summary.build_terminal_turn_diagnostic(self, result)

    def _queue_terminal_summary_request(
        self,
        result: ToolResult,
        *,
        parent_id: str,
        try_alternative: bool = False,
    ) -> Message:
        """Ask the main model for one final, tool-free user-facing summary."""
        return terminal_summary.queue_terminal_summary_request(
            self, result, parent_id=parent_id, try_alternative=try_alternative
        )

    @staticmethod
    def _build_human_terminal_fallback(result: ToolResult) -> str:
        """Do not leak internal exceptions through the deterministic fallback."""
        return terminal_summary.build_human_terminal_fallback(result)

    async def _finalize_terminal_summary_fallback(
        self,
        *,
        result: ToolResult,
        user_message: str,
        turn_start_index: int,
        turn_id: str,
        user_message_id: str,
        parent_id: str,
        contract: Any,
        synthesis_error: BaseException | None = None,
    ) -> Message:
        return await terminal_summary.finalize_terminal_summary_fallback(
            self,
            result=result,
            user_message=user_message,
            turn_start_index=turn_start_index,
            turn_id=turn_id,
            user_message_id=user_message_id,
            parent_id=parent_id,
            contract=contract,
            synthesis_error=synthesis_error,
        )

    @staticmethod
    def _tool_result_console_line(result: ToolResult) -> str:
        return presentation.tool_result_console_line(result)

    def _tool_call_limit_result(self, tool_call: ToolCall, *, limit: int) -> ToolResult:
        result = budget.tool_call_limit_result(tool_call, limit=limit)
        return self._apply_synthetic_tool_result(tool_call, result)

    def _apply_tool_loop_policy(
        self,
        tool_call: ToolCall,
        result: ToolResult,
        *,
        consecutive_failures: int,
        turn_start_index: int = 0,
    ) -> ToolResult:
        """Compatibility entry for callers without a ToolBatch."""
        owner = getattr(self, "_active_guidance_turn_id", "")
        if not owner:
            # Some adapters bypass prepare(). Prefer the message identity
            # when the same index is reused after trimming history.
            messages = getattr(self.agent, "messages", None) or []
            anchor = messages[turn_start_index] if 0 <= turn_start_index < len(messages) else None
            owner = getattr(anchor, "id", "") or turn_start_index
        current = self._direct_tool_retries
        if current is None or current[0] != owner:
            current = self._direct_tool_retries = (owner, loop_guard.RetryState())
        return loop_guard.apply_policy(
            self,
            tool_call,
            result,
            retries=current[1],
            consecutive_failures=consecutive_failures,
            turn_start_index=turn_start_index,
        )

    @staticmethod
    def _should_end_turn_for_tool_result(
        tool_call: ToolCall,
        result: ToolResult,
    ) -> bool:
        """Keep child-scoped termination from escaping a delegation boundary."""

        metadata = dict(result.metadata or {})
        if not bool(metadata.get("should_end_turn")):
            return False
        termination_scope = str(metadata.get("termination_scope") or "").strip().lower()
        delegated_tool = str(tool_call.tool_name or "").strip() in {
            "task",
            "assign_task",
        }
        if delegated_tool and termination_scope in {"child", "subagent"}:
            return False
        return True

    def _tool_call_snapshot(self, tool_call: Any) -> dict[str, Any]:
        return tool_snapshot.capture(tool_call)

    def _tool_call_from_snapshot(self, snapshot: dict[str, Any]) -> ToolCall:
        return tool_snapshot.restore(snapshot)

    async def _turn_session(self) -> Optional[Any]:
        existing_session = getattr(self.agent, "_existing_session", None)
        if existing_session is not None:
            if (
                not getattr(self.agent, "messages", None)
                and getattr(existing_session, "messages", None)
            ):
                self.agent.messages = list(existing_session.messages)
            return existing_session
        try:
            from ..session.manager import SessionManager

            session = await SessionManager.get(self.agent.session_id, agent_snapshot=True)
            if session is not None:
                self.agent._existing_session = session
                if (
                    not getattr(self.agent, "messages", None)
                    and getattr(session, "messages", None)
                ):
                    self.agent.messages = list(session.messages)
            return session
        except Exception:
            return None

    def _event_workdir(self, session: Optional[Any] = None) -> str:
        return str(
            getattr(session, "workdir", "")
            or getattr(self.agent, "workdir", "")
            or os.environ.get("TCODE_WORKDIR", "")
            or os.getcwd()
        )

    def _research_message_by_id(self, message_id: str) -> Optional[Any]:
        return research_events.research_message_by_id(self, message_id)

    def _consume_research_route_metadata(self, content: str, *, turn_id: str) -> str:
        """Strip the internal route block before any Message can be created."""
        return research_events.consume_research_route_metadata(self, content, turn_id=turn_id)

    def _record_research_fallback_usage(self, response: Any) -> None:
        return research_events.record_research_fallback_usage(self, response)

    async def _capture_research_turn_route(
        self,
        *,
        user_message: str,
        turn_id: str,
        allow_model_fallback: bool = True,
    ) -> Optional[Any]:
        """Persist one route per Turn without allowing failures to affect chat."""
        return await research_events.capture_research_turn_route(
            self, user_message=user_message, turn_id=turn_id, allow_model_fallback=allow_model_fallback
        )

    def _append_research_message_event(
        self,
        message_id: str,
        *,
        turn_id: str,
        trace_id: str,
        session: Any,
        parent_event_id: str = "",
    ) -> Optional[Any]:
        return research_events.append_research_message_event(
            self,
            message_id,
            turn_id=turn_id,
            trace_id=trace_id,
            session=session,
            parent_event_id=parent_event_id,
        )

    def _append_research_turn_snapshot(
        self,
        snapshot: dict[str, Any],
        *,
        terminal: bool,
        session: Any,
    ) -> None:
        return research_events.append_research_turn_snapshot(
            self, snapshot, terminal=terminal, session=session
        )

    def _append_session_event(
        self,
        event_type: str,
        *,
        payload: Optional[dict[str, Any]] = None,
        metadata: Optional[dict[str, Any]] = None,
        session: Optional[Any] = None,
    ) -> None:
        """向中央 Canonical Session Log 追加一条 Owner 约束事件。"""
        self._append_session_events([{
            "event_type": event_type, "payload": payload or {}, "metadata": metadata or {},
            "causation_id": str((payload or {}).get("turn_id") or ""),
        }], session=session)

    def _append_session_events(self, events: list[dict[str, Any]], *, session=None) -> None:
        try:
            from ..session.events import SessionEventStore

            SessionEventStore.append_batch(
                session_id=str(
                    getattr(self.agent, "session_id", "")
                    or getattr(session, "id", "")
                    or ""
                ),
                events=events,
                owner={
                    "tenant_id": str(getattr(session, "tenant_id", "") or ""),
                    "user_id": str(getattr(session, "user_id", "") or ""),
                    "workspace_id": str(getattr(session, "workspace_id", "") or ""),
                },
            )
        except Exception:
            pass

    async def _persist_turn_state(
        self,
        *,
        turn_id: str,
        state: str,
        user_message_id: str = "",
        assistant_message_id: str = "",
        final_message_id: str = "",
        iteration: Optional[int] = None,
        pending_tool_call: Optional[ToolCall | dict[str, Any]] = None,
        pending_tool_calls: Optional[list[ToolCall | dict[str, Any]]] = None,
        extra: Optional[dict[str, Any]] = None,
        error: str = "",
        clear_active: bool = False,
    ) -> None:
        normalized_state = str(state or "").strip().lower()
        # A parallel GUI wave must not dispatch, or unlock another lane,
        # without a durable checkpoint of its pending calls and receipts.
        required = normalized_state in {"executing_tool", "tool_result_recorded"} and bool(
            getattr(getattr(self, "_gui_plan", None), "pending", None)
        )
        session = await self._turn_session()
        if session is None:
            if normalized_state == "guidance_applying":
                raise journal.GuidanceNotSaved("无法找到当前会话，已停止应用追加指令。")
            if required:
                raise RuntimeError("无法保存并行任务的恢复点，已停止后续操作。")
            return

        metadata = dict(getattr(session, "metadata", {}) or {})
        self._guidance_lease_phase = normalized_state
        if turn_id:
            try:
                from ..research import trace_id_for_turn

                self.agent._active_research_turn_id = str(turn_id)
                self.agent._active_research_trace_id = trace_id_for_turn(
                    str(getattr(session, "id", "") or ""),
                    str(turn_id),
                )
            except Exception:
                pass

        snapshot, terminal = journal.build_snapshot(
            self,
            metadata,
            turn_id=turn_id,
            normalized_state=normalized_state,
            user_message_id=user_message_id,
            assistant_message_id=assistant_message_id,
            final_message_id=final_message_id,
            iteration=iteration,
            pending_tool_call=pending_tool_call,
            pending_tool_calls=pending_tool_calls,
            extra=extra,
            error=error,
            clear_active=clear_active,
        )
        await journal.commit(self, session, metadata, snapshot, terminal=terminal, required=required)
        await journal.notify_owner(self, turn_id, normalized_state, terminal=terminal)

    async def _persist_completion_fence(self, *, turn_id: str) -> None:
        """Mirror the durable SQLite fence into Session metadata for recovery."""
        return await journal.persist_completion_fence(self, turn_id=turn_id)

    def _has_tool_result_for_call(self, call_id: str) -> bool:
        return tool_snapshot.has_result(getattr(self.agent, "messages", None) or [], call_id)

    def _find_tool_call_in_history(self, call_id: str) -> Optional[ToolCall]:
        return tool_snapshot.find_call(getattr(self.agent, "messages", None) or [], call_id)

    def _missing_tool_call_snapshots(
        self,
        active_turn: dict[str, Any],
    ) -> list[dict[str, Any]]:
        return tool_snapshot.missing_calls(active_turn, has_result=self._has_tool_result_for_call)

    def _append_interrupted_tool_result(
        self,
        tool_call: ToolCall,
        *,
        parent_id: str,
        reason: str,
    ) -> Message:
        return turn_recovery.append_interrupted_tool_result(
            self,
            tool_call,
            parent_id=parent_id,
            reason=reason,
        )

    def _append_skipped_tool_result(
        self,
        tool_call: ToolCall,
        *,
        parent_id: str,
        guidance_ids: list[str],
        boundary_reason: str = "",
        boundary_kind: str = "computer_verification_boundary",
    ) -> Message:
        return turn_recovery.append_skipped_tool_result(
            self,
            tool_call,
            parent_id=parent_id,
            guidance_ids=guidance_ids,
            boundary_reason=boundary_reason,
            boundary_kind=boundary_kind,
        )

    def _neutralize_superseded_turn_evidence(
        self,
        *,
        user_message_id: str,
        guidance_ids: list[str],
    ) -> int:
        return revisions.neutralize_superseded_turn_evidence(
            self,
            user_message_id=user_message_id,
            guidance_ids=guidance_ids,
        )

    async def _claim_pending_guidance(
        self,
        *,
        turn_id: str,
        safe_point: Any,
    ) -> list[Any]:
        return await turn_guidance.claim(self, turn_id=turn_id, safe_point=safe_point)

    @staticmethod
    def _guidance_tool_disposition(tool_call: Optional[ToolCall]) -> dict[str, str]:
        return turn_guidance.tool_disposition(tool_call)

    async def _apply_claimed_guidance(
        self,
        *,
        items: list[Any],
        turn_id: str,
        user_message_id: str,
        iteration: int,
        contract: Any,
        pending_tool_calls: Optional[list[ToolCall]] = None,
        assistant_message_id: str = "",
        previous_tool_call: Optional[ToolCall] = None,
    ) -> tuple[Any, list[Message]]:
        return await turn_guidance.apply_claimed(
            self, items=items, turn_id=turn_id, user_message_id=user_message_id,
            iteration=iteration, contract=contract, pending_tool_calls=pending_tool_calls,
            assistant_message_id=assistant_message_id, previous_tool_call=previous_tool_call,
        )

    async def _apply_pending_guidance(
        self,
        *,
        turn_id: str,
        user_message_id: str,
        safe_point: Any,
        iteration: int,
        contract: Any,
        pending_tool_calls: Optional[list[ToolCall]] = None,
        assistant_message_id: str = "",
        previous_tool_call: Optional[ToolCall] = None,
    ) -> tuple[Any, list[Message]]:
        return await turn_guidance.apply_pending(
            self, turn_id=turn_id, user_message_id=user_message_id, safe_point=safe_point,
            iteration=iteration, contract=contract, pending_tool_calls=pending_tool_calls,
            assistant_message_id=assistant_message_id, previous_tool_call=previous_tool_call,
        )

    def _close_interrupted_tool_runtime(
        self,
        tool_call: ToolCall,
        *,
        reason: str,
    ) -> None:
        """把未返回结果的 Agent Tool Runtime 转为 cancelled，防止前端残留运行中。"""
        return turn_recovery.close_interrupted_tool_runtime(self, tool_call, reason=reason)

    async def _runtime_task_for_tool_snapshot(
        self,
        snapshot: dict[str, Any],
    ) -> Optional[dict[str, Any]]:
        """Resolve a durable runtime task created by a pending tool call."""
        return await turn_recovery.runtime_task_for_tool_snapshot(self, snapshot)

    async def _detached_tool_reference(
        self,
        tool_call: ToolCall,
    ) -> dict[str, Any]:
        """Resolve the durable job or child identity before closing a parent wait."""
        return await turn_recovery.detached_tool_reference(self, tool_call)

    def _append_recovered_runtime_tool_result(
        self,
        tool_call: ToolCall,
        *,
        parent_id: str,
        runtime_task: dict[str, Any],
    ) -> Message:
        """Close an interrupted call with its persisted task state/result."""
        return turn_recovery.append_recovered_runtime_tool_result(
            self, tool_call, parent_id=parent_id, runtime_task=runtime_task
        )

    async def _recover_incomplete_turn_if_needed(self) -> None:
        return await turn_recovery.recover_incomplete_turn_if_needed(self)

    async def mark_waiting_for_user(
        self,
        wait_kind: str,
        payload: Optional[dict[str, Any]] = None,
    ) -> None:
        session = await self._turn_session()
        if session is None:
            return
        active_turn = dict(
            (getattr(session, "metadata", {}) or {}).get(TURN_STATE_METADATA_KEY) or {}
        )
        if not active_turn:
            return
        self._waiting_previous_turn_state = active_turn
        wait_label = str(wait_kind or "user").strip().lower() or "user"
        await self._persist_turn_state(
            turn_id=str(active_turn.get("turn_id", "") or ""),
            state=f"waiting_{wait_label}",
            user_message_id=str(active_turn.get("user_message_id", "") or ""),
            assistant_message_id=str(active_turn.get("assistant_message_id", "") or ""),
            iteration=active_turn.get("iteration"),
            pending_tool_call=active_turn.get("pending_tool_call"),
            pending_tool_calls=active_turn.get("pending_tool_calls"),
            extra={"wait_kind": wait_label, "payload": dict(payload or {})},
        )
        port = getattr(self.agent, "_guidance_port", None)
        owner_id = str(getattr(self.agent, "_guidance_owner_id", "") or "")
        if port is not None and owner_id:
            try:
                await port.defer_pending_for_wait(
                    session_id=str(getattr(self.agent, "session_id", "") or ""),
                    turn_id=str(active_turn.get("turn_id", "") or ""),
                    owner_id=owner_id,
                    reason=wait_label,
                )
            except Exception:
                pass

    async def mark_waiting_for_user_done(self) -> None:
        previous = getattr(self, "_waiting_previous_turn_state", None)
        if not isinstance(previous, dict) or not previous:
            return
        self._waiting_previous_turn_state = None
        await self._persist_turn_state(
            turn_id=str(previous.get("turn_id", "") or ""),
            state=str(previous.get("state", "") or "executing_tool"),
            user_message_id=str(previous.get("user_message_id", "") or ""),
            assistant_message_id=str(previous.get("assistant_message_id", "") or ""),
            iteration=previous.get("iteration"),
            pending_tool_call=previous.get("pending_tool_call"),
            pending_tool_calls=previous.get("pending_tool_calls"),
        )
        port = getattr(self.agent, "_guidance_port", None)
        if port is not None:
            try:
                await port.release_deferred_for_turn(
                    session_id=str(getattr(self.agent, "session_id", "") or ""),
                    turn_id=str(previous.get("turn_id", "") or ""),
                )
            except Exception:
                pass

    def _compaction_state_extra(self) -> dict[str, Any]:
        session = getattr(self.agent, "_existing_session", None)
        return {
            "pre_compaction_revision": int(
                getattr(session, "current_revision", 0) or 0
            ),
            "pre_compaction_message_count": len(
                getattr(self.agent, "messages", []) or []
            ),
        }

    def _collect_downloaded_pdf_paths(self, *, turn_start_index: int) -> list[str]:
        return turn_delivery.collect_downloaded_pdf_paths(self, turn_start_index=turn_start_index)

    @staticmethod
    def _contract_requires_json(contract: Any = None) -> bool:
        return turn_delivery.contract_requires_json(contract)

    def _append_downloaded_pdf_paths(
        self,
        content: str,
        *,
        turn_start_index: int,
        contract: Any = None,
    ) -> str:
        return turn_delivery.append_downloaded_pdf_paths(
            self,
            content,
            turn_start_index=turn_start_index,
            contract=contract,
        )

    async def _maybe_intercept_duplicate_tool_retry(
        self,
        *,
        user_message: str,
        tool_call: ToolCall,
        turn_start_index: int,
    ) -> Optional[ToolResult]:
        return await loop_guard.intercept_retry(
            self,
            user_message=user_message,
            tool_call=tool_call,
            turn_start_index=turn_start_index,
        )

    def _goal_has_chat_deliverable(self, contract: OutcomeContract) -> bool:
        return verification.goal_has_chat_deliverable(self, contract)

    def _goal_has_verified_files(self, contract: OutcomeContract, validation: OutcomeValidationResult) -> bool:
        return verification.goal_has_verified_files(self, contract, validation)

    async def _finalize_turn(
        self,
        *,
        user_message: str,
        final_message: Message,
        turn_messages: list[Message],
        turn_id: str = "",
        user_message_id: str = "",
        completion_state: str = "completed",
    ) -> Message:
        from ..research.citations import repair_knowledge_delimiters

        final_message.content, citation_repairs = repair_knowledge_delimiters(
            final_message.content,
            turn_messages,
            require_read=True,
        )
        if citation_repairs:
            final_message.metadata["citation_format_repairs"] = citation_repairs
        normalized_completion = str(completion_state or "completed").strip().lower()
        if normalized_completion not in TERMINAL_TURN_STATES:
            normalized_completion = "completed"
        self.agent._last_outcome_status = normalized_completion
        final_message.metadata = {**(final_message.metadata or {}), "outcome_status": normalized_completion}
        if turn_id:
            await self._capture_research_turn_route(
                user_message=user_message,
                turn_id=turn_id,
                allow_model_fallback=False,
            )
        completion.attach_grounding(self, final_message, turn_messages)
        self._attach_presented_content_blocks(final_message, turn_messages)
        completion.project_verification(self, final_message, turn_messages, normalized_completion)

        # Hook: agent.response
        response_content = str(getattr(final_message, "content", "") or "")[:500]
        self.agent._emit_agent_hook(
            "agent.response",
            {
                "agent": self.agent.agent_info.name,
                "session_id": self.agent.session_id,
                "response_preview": response_content,
                "turn_count": len(turn_messages),
            },
        )

        reflection = None
        defer_reflection = (
            normalized_completion == "completed" and getattr(final_message, "presentation", None) == "image_answer"
            and not getattr(self.agent, "_improvement", None)
        )
        if not defer_reflection:
            try:
                reflection = await _turn_io(
                    LearningManager.capture_turn,
                    agent=self.agent,
                    user_message=user_message,
                    final_message=final_message,
                    turn_messages=turn_messages,
                )
            except Exception as exc:
                print(f"[LEARNING] capture_turn failed: {exc}")

        if self.agent._existing_session:
            self.agent._existing_session.messages = list(self.agent.messages)
        if turn_id:
            await self._persist_turn_state(
                turn_id=turn_id,
                state=normalized_completion,
                user_message_id=user_message_id,
                final_message_id=final_message.id,
                extra=completion.checkpoint_extra(self, final_message, turn_id),
                clear_active=True,
            )
        if defer_reflection:
            try:
                self._defer_image_reflection(user_message, final_message, turn_messages)
            except Exception as exc:
                print(f"[LEARNING] unable to schedule capture: {type(exc).__name__}")
        if reflection is not None and getattr(self.agent, "_improvement", None):
            from ..learning.feedback import finish_chat

            await finish_chat(self.agent, reflection, final_message, normalized_completion)
        return final_message

    async def run(
        self,
        user_message: str,
        output_format: Optional[dict[str, Any]] = None,
        outcome_contract: Optional[dict[str, Any]] = None,
    ) -> Message:
        """通过唯一 Turn 状态机完成非流式调用并返回最终消息。

        非流式入口只负责消费 canonical message stream，不再复制模型、工具、
        Checkpoint 或 Finalize 循环。
        """

        driver = TurnDriver(self._drive_turn_with_lease)
        return await driver.complete(
            user_message,
            output_format,
            outcome_contract,
        )

    async def run_stream(
        self,
        user_message: str,
        output_format: Optional[dict[str, Any]] = None,
        outcome_contract: Optional[dict[str, Any]] = None,
    ) -> AsyncIterator[Message]:
        """通过唯一 Turn 状态机逐条投影流式消息。"""

        driver = TurnDriver(self._drive_turn_with_lease)
        async with aclosing(driver.stream(user_message, output_format, outcome_contract)) as stream:
            async for message in stream:
                yield message

    async def _drive_turn_with_lease(self, *args, **kwargs) -> AsyncIterator[Message]:
        """Forward the canonical stream while its owner and resources are live."""
        async with lifecycle.TurnLifecycle(self) as lease:
            await self._emit_llm_progress("preparing", iteration=0)
            async with aclosing(self._drive_turn(*args, **kwargs)) as stream:
                async for message in stream:
                    if not lease.turn_id:
                        lease.bind(getattr(self, "_active_guidance_turn_id", ""))
                    yield message

    async def _prepare_turn(
        self,
        user_message: str,
        output_format: Optional[dict[str, Any]],
        outcome_contract: Optional[dict[str, Any]],
    ) -> tuple[Message, int, OutcomeContract]:
        return await bootstrap.prepare(self, user_message, output_format, outcome_contract, turn_io=_turn_io)

    async def _compact_turn_context(
        self, *, turn_id: str, user_message_id: str, iteration: int,
    ) -> None:
        """Compact context and persist the terminal checkpoint if it fails."""
        async def before_compact():
            await self._persist_turn_state(
                turn_id=turn_id,
                state="compacting",
                user_message_id=user_message_id,
                iteration=iteration,
                extra=self._compaction_state_extra(),
            )

        try:
            await self.agent._check_auto_compact(before_compact=before_compact)
        except (asyncio.CancelledError, KeyboardInterrupt):
            await self._persist_turn_state(
                turn_id=turn_id,
                state="interrupted",
                user_message_id=user_message_id,
                iteration=iteration,
                error="Interrupted while compacting context.",
                clear_active=True,
            )
            raise
        except Exception as exc:
            await self._persist_turn_state(
                turn_id=turn_id,
                state="failed",
                user_message_id=user_message_id,
                iteration=iteration,
                error=str(exc),
                clear_active=True,
            )
            raise

    async def _record_assistant_response(
        self, *, response_content: str, tool_calls: Any, model_response: Any,
        stream_message_id: str, streamed: bool, turn_id: str,
        user_message_id: str, iteration: int, goal_chat: bool = False, host_tool_dispatch: bool = False,
        image_answer: bool = False,
        turn_start_index: int | None = None,
    ) -> Message:
        return await recording.record(
            self,
            response_content=response_content,
            tool_calls=tool_calls,
            model_response=model_response,
            stream_message_id=stream_message_id,
            streamed=streamed,
            turn_id=turn_id,
            user_message_id=user_message_id,
            iteration=iteration,
            goal_chat=goal_chat,
            host_tool_dispatch=host_tool_dispatch,
            image_answer=image_answer,
            turn_start_index=turn_start_index,
        )

    async def _append_public_tool_progress(
        self, tool_call: ToolCall, *, assistant_msg: Message,
        turn_start_index: int, turn_id: str, user_message_id: str, iteration: int,
    ) -> Optional[Message]:
        """Publish explicit public facts under their own message ID.

        Workflow owns its cumulative reply. Ordinary model commentary remains
        primary; unknown outputs are not summarized or sent to another model.
        """
        commentary = progress.tool_commentary(
            self.agent, tool_call, assistant_msg=assistant_msg, turn_start_index=turn_start_index,
        )
        if commentary is None:
            return None
        self.agent.messages.append(commentary)
        await self._persist_turn_state(
            turn_id=turn_id, state="tool_result_recorded", user_message_id=user_message_id,
            assistant_message_id=commentary.id, iteration=iteration,
        )
        await self._emit_model_output_event(
            status="completed", iteration=iteration, message_id=commentary.id,
            content=commentary.content, presentation="commentary",
        )
        return commentary

    async def _execute_turn_tool(
        self, tool_call: ToolCall, *, assistant_msg: Message,
        turn_id: str, user_message_id: str, iteration: int,
    ) -> ToolResult:
        """Execute a tool and record interruption before propagating cancellation."""
        if tool_call.start_time is None:
            tool_call.start_time = self.agent._current_time()
        tool_call.state = ToolState.RUNNING
        await self._persist_turn_state(
            turn_id=turn_id,
            state="executing_tool",
            user_message_id=user_message_id,
            assistant_message_id=assistant_msg.id,
            iteration=iteration,
            pending_tool_call=tool_call,
            pending_tool_calls=assistant_msg.tool_calls,
        )
        try:
            result = await self._execute_tool_with_heartbeat(
                tool_call,
                iteration=iteration,
            )
        except (asyncio.CancelledError, KeyboardInterrupt):
            reason = "Tool execution was interrupted before a result was recorded."
            if not self._has_tool_result_for_call(tool_call.call_id):
                self._append_interrupted_tool_result(
                    tool_call,
                    parent_id=assistant_msg.id,
                    reason=reason,
                )
            await self._persist_turn_state(
                turn_id=turn_id,
                state="interrupted",
                user_message_id=user_message_id,
                assistant_message_id=assistant_msg.id,
                iteration=iteration,
                pending_tool_call=tool_call,
                pending_tool_calls=assistant_msg.tool_calls,
                error=reason,
                clear_active=True,
            )
            raise
        return result

    async def _check_final_answer_guards(
        self, assistant_msg: Message, *, turn_start_index: int,
        turn_id: str, user_message_id: str, iteration: int, contract: OutcomeContract | None = None,
    ) -> Optional[Message]:
        return await verification.check_final_answer_guards(
            self,
            assistant_msg,
            turn_start_index=turn_start_index,
            turn_id=turn_id,
            user_message_id=user_message_id,
            iteration=iteration,
            contract=contract,
        )

    def _merge_delivery_findings(self, assistant_msg, validation):
        return verification.merge_delivery_findings(self, assistant_msg, validation)

    @record_asset_turn
    async def _drive_turn(
        self,
        user_message: str,
        output_format: Optional[dict[str, Any]] = None,
        outcome_contract: Optional[dict[str, Any]] = None,
    ) -> AsyncIterator[Message]:
        """执行一个流式 Agent turn，按生成顺序交付过程和结果消息。

        参数:
            user_message: 当前用户输入。
            output_format: 可选的结构化输出要求。
            outcome_contract: 可选的任务结果契约。

        生成:
            commentary、tool result 与最终 Message；中止和异常仍按原语义传播。
        """

        from ..runtime.guidance import GuidanceSafePoint
        from .turn import batch, delivery, model, preparation, response
        from .turn.state import Iteration, ToolBatch, TurnState

        started = time.monotonic()
        await self.drain_reflection()
        user_msg, turn_start_index, contract = await self._prepare_turn(
            user_message, output_format, outcome_contract,
        )
        # Only this run owns the cache. Never put cached observations in session state.
        self._image_observations = {}
        turn = TurnState(
            engine=self,
            user_message=user_message,
            user=user_msg,
            start=turn_start_index,
            contract=contract,
            turn_id=f"turn-{user_msg.id}",
            started=started,
            goal_preparation=bool(getattr(self.agent, "_goal_queue_preparation", False)),
            text_repair=getattr(self.agent, "_goal_text_repair", False) is True,
        )
        selected_skill_loader = getattr(self.agent, "_preload_selected_skills", None)
        if not (turn.goal_preparation or turn.text_repair or getattr(self, "approved_context", False)):
            if callable(selected_skill_loader):
                for message in await selected_skill_loader(parent_msg_id=user_msg.id):
                    yield message
            recommended = await self._safe_preload_recommended_skill(parent_msg_id=user_msg.id)
            if recommended is not None:
                await self._persist_turn_state(
                    turn_id=turn.turn_id, state="preparing", user_message_id=user_msg.id,
                )
                yield recommended

        for message in await turn.pending(GuidanceSafePoint.AFTER_RECOVERY):
            yield message
        await preparation.initialize(turn)

        while turn.iteration < turn.max_iterations and not self.agent._abort_event.is_set():
            step = Iteration(cycle_start=time.monotonic())
            if turn.goal_preparation and turn.iteration >= self.agent.agent_info.steps:
                break
            turn.iteration += 1
            preparation.budget_notices(turn)
            guidance = await turn.pending(GuidanceSafePoint.BEFORE_COMPACTION)
            for message in guidance:
                yield message
            await preparation.prepare_tools(turn, step, guidance)
            turn.tool_setup_ms += step.tool_setup_ms

            guidance = await turn.pending(GuidanceSafePoint.BEFORE_MODEL_CALL)
            if guidance:
                for message in guidance:
                    yield message
                continue

            previous_handler = await model.prepare(turn, step)
            try:
                reply, guidance = await model.decide(turn, step, previous_handler)
                if reply is None:
                    await response.discard_preview(turn, step)
                    for message in guidance:
                        yield message
                    continue
            except (asyncio.CancelledError, KeyboardInterrupt):
                await response.discard_preview(turn, step)
                await self._persist_turn_state(
                    turn_id=turn.turn_id,
                    state="interrupted",
                    user_message_id=turn.user.id,
                    iteration=turn.iteration,
                    error="Interrupted while waiting for the model response.",
                    clear_active=True,
                )
                raise
            except Exception as exc:
                await response.discard_preview(turn, step)
                fallback = await model.recover(turn, step, exc)
                if fallback is None:
                    raise
                yield fallback
                return

            phase = "Browser step ready" if step.browser_step else "LLM response received"
            if step.image_request:
                phase = "Image read ready"
            print(
                f"[Agent] {phase}: session={self.agent.session_id}, "
                f"iteration={turn.iteration}"
            )

            if response.interrupted(turn, reply):
                await response.discard_preview(turn, step)
                yield await response.deliver_draft(turn, step, reply)
                return
            if note := await response.preceding_note(turn, step, reply):
                yield note
            assistant = await response.publish(turn, step, reply)
            await response.discard_preview(turn, step)
            if assistant is None:
                continue
            turn.last_assistant = assistant
            yield assistant
            if assistant.metadata.get("commentary_only"):
                # A display-only step is neither a tool receipt nor an answer.
                continue

            if reply.calls:
                proposal = ToolBatch(turn, step, assistant)
                async with aclosing(batch.run(proposal)) as stream:
                    async for message in stream:
                        yield message
                if proposal.finished:
                    return
                continue

            candidate, updates = await delivery.evaluate(turn, step, reply, assistant)
            for message in updates:
                yield message
            if candidate is None:
                continue

            guidance = await turn.pending(GuidanceSafePoint.BEFORE_FINALIZE, assistant_message_id=assistant.id)
            if guidance:
                assistant.metadata["superseded_by_guidance"] = True
                for message in guidance:
                    yield message
                continue
            if not await turn.fence_completion():
                assistant.metadata["superseded_by_guidance"] = True
                await asyncio.sleep(0.05)
                continue
            delivery.accept(turn, reply, assistant, candidate)
            break

        if (turn.accepted_answer is None and turn.iteration >= turn.max_iterations
                and self._can_deliver_interrupted_turn(turn.contract)):
            yield await turn.interrupt("turn_budget", "整理剩余结果")
            return
        replacement = await delivery.finish(turn)
        if replacement is not None:
            yield replacement
