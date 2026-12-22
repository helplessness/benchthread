"""Agent 运行主循环。

这层只负责一轮对话如何推进，不关心具体工具细节。
"""

from __future__ import annotations

import json
import hashlib
import os
import asyncio
import re
import time
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any, AsyncIterator, Optional

if TYPE_CHECKING:
    from ..guard.outcome_guard import OutcomeValidationResult
    from ..task.outcome_contract import OutcomeContract

from ..learning import LearningManager
from ..presentation import collect_presented_image_blocks, normalize_content_blocks
from ..providers.base import ModelOutputBudgetError, ProviderConnectionError, ProviderRequestError  # noqa: F401
from ..session.usage import normalize_usage
from ..tools.capabilities import get_tool_capability
from ..runtime.computer import ComputerCycleTimer, computer_operation, is_computer_tool  # noqa: F401
from .core import budget
from .events import presentation, progress
from .gui_recovery import GuiRounds  # noqa: F401
from .model import invocation
from .state import snapshot as tool_snapshot
from .tools import execution, loop_guard
from ..types import Message, ToolCall, ToolResult, ToolState, Usage
from .turn_driver import TurnDriver
from ..runtime.asset_history import record_asset_turn
from ..runtime.task_runtime import TERMINAL_TURN_STATES

# Preserve the original engine import paths for goal mode, adapters and plugins.
from .turn.policy import (  # noqa: F401
    _ACCEPTED_WORK_HINT,
    _GOAL_EVIDENCE_MCP,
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
    _workflow_stage_uses_its_own_validation,
)

TURN_STATE_METADATA_KEY = "active_turn"
LAST_TURN_METADATA_KEY = "last_turn"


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
        try:
            raw = float(
                os.environ.get("TCODE_RECOMMENDED_SKILL_PRELOAD_TIMEOUT_SECONDS", "4")
            )
        except Exception:
            raw = 4.0
        return max(0.5, min(raw, 30.0))

    def _tool_definitions_timeout_seconds(self) -> float:
        try:
            raw = float(
                os.environ.get("TCODE_TOOL_DEFINITIONS_TIMEOUT_SECONDS", "12")
            )
        except Exception:
            raw = 12.0
        return max(1.0, min(raw, 300.0))

    def _session_persistence_timeout_seconds(self) -> float:
        try:
            raw = float(
                os.environ.get("TCODE_SESSION_PERSIST_TIMEOUT_SECONDS", "15")
            )
        except Exception:
            raw = 15.0
        if raw <= 0:
            return 0.0
        return max(0.5, min(raw, 120.0))

    def _tool_heartbeat_interval_seconds(self) -> float:
        try:
            raw = float(os.environ.get("TCODE_TOOL_HEARTBEAT_SECONDS", "12"))
        except Exception:
            raw = 12.0
        if raw <= 0:
            return 0.0
        return max(3.0, min(raw, 120.0))

    @staticmethod
    def _guidance_batch_window_seconds() -> float:
        try:
            milliseconds = float(
                os.environ.get("TCODE_GUIDANCE_BATCH_WINDOW_MS", "100") or 100
            )
        except (TypeError, ValueError):
            milliseconds = 100.0
        return max(0.0, min(0.5, milliseconds / 1000.0))

    @staticmethod
    def _guidance_model_cancel_timeout_seconds() -> float:
        try:
            seconds = float(
                os.environ.get(
                    "TCODE_GUIDANCE_MODEL_CANCEL_TIMEOUT_SECONDS", "2"
                )
                or 2
            )
        except (TypeError, ValueError):
            seconds = 2.0
        return max(0.5, min(10.0, seconds))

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

    def _context_check_process_message(self, *, iteration: int) -> str:
        return presentation.context_check_process_message(iteration=iteration)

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
        from ..guard import (
            deterministic_verifier_enabled,
            outcome_guard_enabled,
            validate_outcome,
            validate_outcome_deterministic,
        )
        from ..guard.outcome_guard import OutcomeValidationResult
        from ..runtime.evidence_ledger import EvidenceLedger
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
        is_async_continuation = (
            str(getattr(plan, "reason_code", "") or "")
            == "async_result_continuation"
        )
        async_receipt = dict(
            getattr(self.agent, "_active_async_completion_receipt", {}) or {}
        )
        if is_async_continuation:
            criterion_id = str(
                getattr(
                    (list(getattr(contract, "success_criteria", []) or []) or [None])[0],
                    "criterion_id",
                    "async_completion_receipt",
                )
                or "async_completion_receipt"
            )
            if async_receipt.get("validated") is True:
                validation = OutcomeValidationResult(
                    verdict="pass",
                    validator="deterministic",
                    criterion_results=[
                        {
                            "criterion_id": criterion_id,
                            "status": "pass",
                            "reason_code": "trusted_async_completion_receipt",
                            "evidence_refs": [
                                str(async_receipt.get("event_id") or "")
                            ],
                            "artifact_refs": [
                                str(async_receipt.get("bundle_id") or "")
                            ] if str(async_receipt.get("bundle_id") or "") else [],
                            "observations": [
                                "host_recorded_completion",
                                "job_protocol_result_validated",
                            ],
                        }
                    ],
                    goal_status="SATISFIED",
                    proof_level="P1",
                    required_proof_level="P1",
                    achieved_proof_level="P1",
                    verification_status="VERIFIED",
                    confidence=1.0,
                    confidence_components={
                        "objective_checks": 1.0,
                        "evidence_coverage": 1.0,
                        "independent_validator": 1.0,
                        "agreement": 1.0,
                    },
                    validator_confidence=1.0,
                )
            else:
                validation = OutcomeValidationResult(
                    verdict="blocked",
                    failed_criteria=[criterion_id],
                    warnings=[
                        "The continuation prompt did not match an available host-owned async completion event."
                    ],
                    validator="deterministic",
                    criterion_results=[
                        {
                            "criterion_id": criterion_id,
                            "status": "fail",
                            "reason_code": "missing_trusted_async_completion_receipt",
                            "evidence_refs": [],
                            "artifact_refs": [],
                            "observations": [],
                        }
                    ],
                    goal_status="BLOCKED",
                    proof_level="P1",
                    required_proof_level="P1",
                    achieved_proof_level="P0",
                    verification_status="UNVERIFIED",
                    confidence=0.0,
                    validator_confidence=1.0,
                )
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

        from ..tools.builtin.goal_checkpoint import goal_checkpoint_active
        from ..runtime.async_resume import active_resume
        ordinary_chat = (not goal_checkpoint_active.get() and not active_resume.get()
                         and not async_receipt and not _workflow_stage_uses_its_own_validation(self.agent))
        ordinary_sources = (ordinary_chat and not any(d.required and d.kind != "message" for d in contract.deliverables)
                            and not any(c.required and c.expected_artifacts for c in contract.success_criteria))
        turn_messages = self.agent.messages[turn_start_index:]
        ledger = EvidenceLedger.from_messages(
            turn_messages,
            turn_id=str(getattr(self, "_active_guidance_turn_id", "") or ""),
            include_web_evidence=ordinary_sources,
            ordinary_source_review=ordinary_sources,
        )
        local_queue = any(entry.references.get("local_queue_receipt") for entry in ledger.entries)
        ledger.ordinary_source_review = ordinary_sources and not local_queue
        planning = (contract.metadata or {}).get("planning")
        automatic = (not local_queue and isinstance(planning, dict)
                     and planning.get("source") == "automatic")
        file_delivery = (automatic and planning.get("reason_code") == "explicit_file_mutation_target"
                         and any(c.required and c.expected_artifacts for c in contract.success_criteria))
        json_reply = automatic and planning.get("reason_code") == "structured_output_requirement"
        if ordinary_chat and (ledger.ordinary_source_review or file_delivery or json_reply):
            from ..runtime.goal_evidence import attach_ordinary_reads
            attach_ordinary_reads(ledger, turn_messages, getattr(self.agent, "workdir", None),
                                  file_delivery=file_delivery)
        elif (goal_checkpoint_active.get() and not local_queue and not active_resume.get()
              and not async_receipt and (file_delivery or self._goal_has_chat_deliverable(contract))):
            from ..runtime.goal_evidence import attach_goal_turn_reads
            attach_goal_turn_reads(ledger, turn_messages, session,
                                   file_history=self.agent.messages[:turn_start_index] if file_delivery else None)
        enforce_v2 = deterministic_verifier_enabled()
        if guard_is_enabled:
            await self._emit_outcome_progress(
                "running",
                repair_attempt=repair_attempt,
            )
            await _turn_io(
                self._append_session_event, "outcome.goal.verification_requested",
                payload={
                    "contract_id": contract.contract_id,
                    "goal_id": contract.goal_id,
                    "repair_attempt": repair_attempt,
                },
            )
            if ordinary_chat and not terminal_blocked and not local_queue and getattr(self.agent, "_improvement", None):
                from ..learning.review import prepare
                await prepare(self.agent._improvement, session, ledger, turn_messages, content, contract, settings)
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
            shadow = validate_outcome_deterministic(
                content,
                contract,
                ledger=ledger,
                schema_validator=self.agent._validate_json_schema_text,
                workspace_root=str(getattr(self.agent, "workdir", "") or ""),
                enforce_v2=enforce_v2,
            )
            validation = OutcomeValidationResult(
                verdict="pass",
                failed_criteria=list(shadow.failed_criteria),
                unsupported_claims=list(shadow.unsupported_claims),
                missing_deliverables=list(shadow.missing_deliverables),
                warnings=[
                    "Outcome Guard is disabled; this Proof Pack is observational only."
                ],
                validator="disabled",
                criterion_results=list(shadow.criterion_results),
                goal_status="UNVERIFIED",
                proof_level=contract.required_proof_level,
                required_proof_level=contract.required_proof_level,
                achieved_proof_level=shadow.achieved_proof_level,
            )
        if guard_is_enabled and terminal_blocked and validation.verification_status == "VERIFIED":
            # A good explanation of the stop does not verify completion of the blocked operation.
            validation.verdict = "partial"
            validation.verification_status = "PARTIAL"
            validation.goal_status = "UNVERIFIED"
            validation.confidence = min(validation.confidence, 0.69)
            validation.warnings.append("本轮工具执行受阻，已保留可交付的部分。")
        if guard_is_enabled and repair_attempt:
            unread = self._report_repair_readback(turn_start_index)
            if unread:
                validation.verdict = 'partial'
                validation.verification_status = 'PARTIAL'
                validation.goal_status = 'ACTIVE'
                validation.confidence = min(validation.confidence, 0.69)
                validation.failed_criteria.append('最终版本缺少完整读回：' + ', '.join(sorted(unread)))
        if guard_is_enabled:
            from ..guard.outcome_guard import advisory_outcome_validation, verification_repair_limit
            advisory_outcome_validation(validation, settings["mode"])
            contract.max_repair_attempts = min(contract.max_repair_attempts, verification_repair_limit(settings["mode"]))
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
        # Keep all results of one validation together. Appending each criterion
        # separately rereads the entire journal and can race a sibling's write.
        events = []
        for criterion_result in validation.criterion_results:
            events.append(dict(
                event_type="outcome.criterion.verification_completed",
                payload={
                    "contract_id": contract.contract_id,
                    "goal_id": contract.goal_id,
                    "criterion_result": dict(criterion_result),
                    "required_proof_level": validation.required_proof_level,
                    "achieved_proof_level": validation.achieved_proof_level,
                    "repair_attempt": repair_attempt,
                },
                metadata={
                    "criterion_id": str(criterion_result.get("criterion_id") or ""),
                    "status": str(criterion_result.get("status") or ""),
                },
            ))
        events.append(dict(
            event_type="turn.outcome_validation",
            payload={
                "validation": payload,
                "contract": contract.to_dict(),
                "evidence": ledger.compact(max_entries=20),
                **({"applied_user_guidance": list(ledger.applied_user_guidance)}
                   if ledger.applied_user_guidance else {}),
                "repair_attempt": repair_attempt,
            },
            metadata={"verdict": validation.verdict},
        ))
        if guard_is_enabled:
            events.append(dict(
                event_type=(
                    "outcome.goal.satisfied"
                    if validation.goal_status == "SATISFIED"
                    else "outcome.goal.verification_failed"
                ),
                payload={
                    "contract_id": contract.contract_id,
                    "goal_id": contract.goal_id,
                    "goal_status": validation.goal_status,
                    "verdict": validation.verdict,
                    "required_proof_level": validation.required_proof_level,
                    "achieved_proof_level": validation.achieved_proof_level,
                    "repair_attempt": repair_attempt,
                },
                metadata={"goal_status": validation.goal_status},
            ))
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

        from ..runtime.proof_pack import ProofPack

        proof_pack = ProofPack.build(
            contract=contract,
            validation=validation,
            ledger=ledger,
            candidate=content,
            workspace_root=str(getattr(self.agent, "workdir", "") or "") or None,
        )
        proof_payload = {
            "json": proof_pack.to_dict(),
            "markdown": proof_pack.to_markdown(),
        }
        self.agent._last_proof_pack = proof_payload
        self._append_session_event(
            "outcome.proof_pack.generated",
            payload={
                "contract_id": contract.contract_id,
                "goal_id": contract.goal_id,
                "proof_pack": proof_payload["json"],
            },
            metadata={
                "proof_pack_id": proof_payload["json"].get("proof_pack_id", ""),
                "goal_status": proof_payload["json"].get("outcome", {}).get(
                    "status", ""
                ),
                "achieved_proof_level": proof_payload["json"].get("outcome", {}).get(
                    "achieved_proof_level", "P0"
                ),
            },
        )
        return proof_payload

    @staticmethod
    def _outcome_repair_prompt(
        contract: Any, validation: Any, *, applied_guidance: tuple[str, ...] = ()
    ) -> str:
        payload = {
            "goal": contract.goal,
            "applied_user_guidance": applied_guidance,
            "failed_criteria": validation.failed_criteria,
            "unsupported_claims": validation.unsupported_claims,
            "missing_deliverables": validation.missing_deliverables,
            "repair_instructions": validation.repair_instructions,
            "criteria": [
                {"id": item.criterion_id, "description": item.description}
                for item in getattr(contract, 'success_criteria', [])
                if item.criterion_id in validation.failed_criteria
            ],
        }
        return (
            "[OUTCOME VALIDATION REPAIR]\n"
            "The candidate response is not yet an acceptable final deliverable. "
            "Revise it to satisfy the current user request and the validation report. "
            "Preserve working parts of the candidate, including applied user guidance. "
            "If guidance conflicts with the original request, follow the latest applicable guidance. "
            "Do not describe progress as completion. Reuse existing tool evidence; call "
            "additional tools only when required evidence is genuinely missing. Return the "
            "actual requested deliverable, not a plan or an offer to continue. "
            "Do not call question to ask for acceptance of the result: deliver the revised "
            "candidate for host validation; any outcome confirmation belongs to its result card.\n\n"
            + json.dumps(payload, ensure_ascii=False)
        )

    def _local_report_repair_paths(self, turn_start_index: int) -> dict[str, set[str]]:
        """Repair only local text reports already written in this turn, with existing sources."""
        if not getattr(self.agent, 'workdir', None):
            return {'read': set(), 'write': set()}
        root = Path(self.agent.workdir).resolve()
        paths: dict[str, set[str]] = {'read': set(), 'write': set()}
        for message in self.agent.messages[turn_start_index:]:
            for call in message.tool_calls or []:
                if call.tool_name not in paths or self._tool_call_failed(call):
                    continue
                if getattr(call.state, 'value', call.state) != 'completed':
                    continue
                raw = str((call.arguments or {}).get('filePath') or '')
                path = self._local_report_repair_path(raw)
                if path and path.suffix.lower() in {'.md', '.txt', '.rst'} and path.is_file() and path.is_relative_to(root):
                    paths['read'].add(str(path))
                    if call.tool_name == 'write':
                        paths['write'].add(str(path))
        return paths if paths['write'] else {'read': set(), 'write': set()}

    @staticmethod
    def _repair_protocol_fallback(content: str, previous_candidate: str) -> Optional[str]:
        if not re.search(r"<[｜|]+DSML[｜|]+\s*(?:calls|invoke|function_calls)\b", content or ""):
            return None
        return (previous_candidate.strip() + '\n\n修订未执行：模型返回了非正式工具片段，未据此写入文件。已有文件保留，当前结果仍需完成审查。').strip()

    def _local_report_repair_path(self, raw: str) -> Optional[Path]:
        if not raw or '://' in raw:
            return None
        root = Path(self.agent.workdir).resolve()
        if raw.startswith('/workspace/'):
            raw = raw[len('/workspace/'):]
        try:
            return (root / raw).resolve()
        except (OSError, ValueError):
            return None

    def _report_repair_calls_allowed(self, calls, paths, remaining: int, *, pending_reads=None, written=None) -> bool:
        if not calls or len(calls) > remaining:
            return False
        pending = set(pending_reads or ())
        changed = set(written or ())
        has_write = False
        reads: set[str] = set()
        writes: set[str] = set()
        for call in calls:
            if not isinstance(call, dict):
                return False
            function = call.get('function') or {}
            arguments = function.get('arguments')
            if not isinstance(arguments, dict):
                return False
            name = function.get('name')
            path = self._local_report_repair_path(str(arguments.get('filePath') or ''))
            if path is None or str(path) not in paths.get(name, set()):
                return False
            if name == 'write':
                if str(path) in changed:
                    return False
                changed.add(str(path))
                pending.add(str(path))
                writes.add(str(path))
                has_write = True
            elif name == 'read':
                reads.add(str(path))
        # Reserve actual future read calls; proposed parallel reads cannot prove a
        # preceding write was observed. Do not spend the final slot on a write.
        if reads & writes or (has_write and len(calls) + len(pending) > remaining):
            return False
        return True

    def _report_repair_readback(self, turn_start_index: int) -> set[str]:
        from ..subtask_handoff import build_subtask_tool_trace, report_revision_evidence
        by_path: dict[str, list] = {}
        for entry in build_subtask_tool_trace(self.agent.messages[turn_start_index:]):
            path = self._local_report_repair_path(str((entry.get('arguments') or {}).get('filePath') or ''))
            if path is not None:
                by_path.setdefault(str(path), []).append({**entry, 'arguments': {'filePath': str(path),
                    **{k: v for k, v in entry.get('arguments', {}).items() if k != 'filePath'}}})
        # Check each file independently; the shared receipt's display cap must
        # not hide outstanding reads when more than ten reports were written.
        return {path for path, trace in by_path.items() if report_revision_evidence(trace)['unread_file_count']}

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
        text = str(content or "").strip()
        matches = re.findall(
            r"<task_result(?:\s+[^>]*)?>\s*(.*?)\s*</task_result>",
            text,
            flags=re.IGNORECASE | re.DOTALL,
        )
        if len(matches) == 1:
            text = matches[0].strip()
        fenced = re.fullmatch(
            r"```(?:json)?\s*(.*?)\s*```",
            text,
            flags=re.IGNORECASE | re.DOTALL,
        )
        return fenced.group(1).strip() if fenced else text

    def _latest_successful_task_result(self, *, turn_start_index: int) -> str:
        for msg in reversed(self.agent.messages[turn_start_index:]):
            if str(getattr(msg, "role", "") or "") != "tool":
                continue
            tool_calls = list(getattr(msg, "tool_calls", []) or [])
            if not tool_calls:
                continue
            tool_call = tool_calls[0]
            tool_name = str(getattr(tool_call, "tool_name", "") or "").strip()
            if tool_name not in {"task", "assign_task"}:
                continue
            if self._tool_call_failed(tool_call):
                continue
            content = self._unwrap_task_result(getattr(msg, "content", "") or "")
            if content:
                return content
        return ""

    def _latest_successful_tool_checkpoint(self, *, turn_start_index: int) -> str:
        completed_tools: list[str] = []
        artifact_paths: list[str] = []
        latest_preview = ""
        preferred_path_keys = {
            "output_path",
            "host_path",
            "record_path",
            "tables_extract_path",
            "full_text_md_path",
            "visual_manifest_path",
            "pdf_path",
        }

        def _collect_paths(value: Any, *, depth: int = 0) -> None:
            if depth > 4 or len(artifact_paths) >= 8:
                return
            if isinstance(value, dict):
                for key, item in value.items():
                    if len(artifact_paths) >= 8:
                        return
                    if str(key) in preferred_path_keys and isinstance(item, str):
                        path = item.strip()
                        if path and path not in artifact_paths:
                            artifact_paths.append(path)
                    elif isinstance(item, (dict, list)):
                        _collect_paths(item, depth=depth + 1)
            elif isinstance(value, list):
                for item in value[:20]:
                    _collect_paths(item, depth=depth + 1)

        for msg in reversed(self.agent.messages[turn_start_index:]):
            if str(getattr(msg, "role", "") or "") != "tool":
                continue
            tool_calls = list(getattr(msg, "tool_calls", []) or [])
            for tool_call in tool_calls:
                if self._tool_call_failed(tool_call):
                    continue
                tool_name = str(getattr(tool_call, "tool_name", "") or "").strip()
                if tool_name and tool_name not in completed_tools:
                    completed_tools.append(tool_name)
                _collect_paths(dict(getattr(tool_call, "metadata", {}) or {}))
            if not latest_preview:
                content = str(getattr(msg, "content", "") or "").strip()
                if content:
                    latest_preview = (
                        content
                        if len(content) <= 2400
                        else content[:2400] + " ...[preview truncated]"
                    )
            if len(completed_tools) >= 6 and (artifact_paths or latest_preview):
                break

        if not completed_tools or (not artifact_paths and not latest_preview):
            return ""
        lines = [
            "子代理已完成工具步骤，但最终模型整理响应超时。以下为可恢复的部分结果。",
            "- status: partial",
            f"- completed_tools: {', '.join(reversed(completed_tools))}",
        ]
        if artifact_paths:
            lines.append("- artifact_paths:")
            lines.extend(f"  - {path}" for path in artifact_paths)
        if latest_preview:
            lines.extend(["- latest_tool_preview:", latest_preview])
        return "\n".join(lines)

    def _task_result_timeout_fallback_block_reason(self, *, turn_start_index: int) -> str:
        validation = getattr(self.agent, "_last_outcome_validation", {}) or {}
        if isinstance(validation, dict) and validation.get("verdict") == "repair":
            return "outcome_validation_repair"
        for msg in reversed(self.agent.messages[turn_start_index:]):
            if str(getattr(msg, "role", "") or "") != "user":
                continue
            content = str(getattr(msg, "content", "") or "").lstrip()
            if content.startswith("[OUTCOME VALIDATION REPAIR]"):
                return "outcome_repair_prompt"
        return ""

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
        from ..guard import validate_outcome_deterministic

        schema_validator = getattr(
            self.agent,
            "_validate_json_schema_text",
            None,
        )
        validation = validate_outcome_deterministic(
            content,
            contract,
            schema_validator=schema_validator,
        )
        if validation.verdict == "pass":
            return content, validation

        partial_policy = str(
            getattr(contract, "partial_result_policy", "") or ""
        ).strip().lower()
        if partial_policy != "return_partial_with_warnings":
            return "", validation

        required_deliverables = [
            item
            for item in (getattr(contract, "deliverables", []) or [])
            if bool(getattr(item, "required", True))
        ]
        requires_json = any(
            str(getattr(item, "kind", "") or "").strip().lower() == "json"
            for item in required_deliverables
        )
        if not requires_json:
            return "", validation

        partial_content = json.dumps(
            {
                "status": "partial",
                "outcome_status": "partial",
                "source": f"{source}_partial_envelope",
                "completed_result": content,
                "warnings": [
                    "Final model synthesis timed out; this response preserves the latest "
                    "completed task or tool result.",
                    str(error)[:1000],
                ],
            },
            ensure_ascii=False,
        )
        partial_validation = validate_outcome_deterministic(
            partial_content,
            contract,
            schema_validator=schema_validator,
        )
        if partial_validation.verdict != "pass":
            return "", validation
        return partial_content, partial_validation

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
        if not self._is_llm_timeout_error(error):
            return None
        block_reason = self._task_result_timeout_fallback_block_reason(
            turn_start_index=turn_start_index,
        )
        if block_reason:
            self._append_session_event(
                "turn.llm_timeout_fallback_skipped",
                payload={
                    "turn_id": turn_id,
                    "error": str(error)[:1000],
                    "reason": block_reason,
                },
                metadata={"recovered": False},
            )
            return None
        content = self._latest_successful_task_result(
            turn_start_index=turn_start_index,
        )
        source = "latest_successful_task_result"
        if not content:
            content = self._latest_successful_tool_checkpoint(
                turn_start_index=turn_start_index,
            )
            source = "latest_successful_tool_checkpoint"
        if not content:
            return None
        if contract is not None:
            compatible_content, validation = self._contract_compatible_timeout_fallback(
                content=content,
                source=source,
                error=error,
                contract=contract,
            )
            if not compatible_content:
                self._append_session_event(
                    "turn.llm_timeout_fallback_skipped",
                    payload={
                        "turn_id": turn_id,
                        "error": str(error)[:1000],
                        "reason": "fallback_candidate_failed_contract",
                        "validation": validation.to_dict(),
                    },
                    metadata={"recovered": False},
                )
                return None
            if compatible_content != content:
                source = f"{source}_partial_envelope"
                content = compatible_content
        final_msg = Message(
            role="assistant",
            content=content,
            id=self.agent._generate_id(),
            parent_id=parent_id,
        )
        self.agent.messages.append(final_msg)
        self._append_session_event(
            "turn.llm_timeout_fallback",
            payload={
                "turn_id": turn_id,
                "error": str(error)[:1000],
                "source": source,
            },
            metadata={"recovered": True},
        )
        self.agent._last_outcome_status = "partial"
        self.agent._last_outcome_validation = {
            "verdict": "partial",
            "failed_criteria": ["final model synthesis timed out"],
            "warnings": [str(error)[:1000]],
            "validator": "timeout_fallback",
        }
        return await self._finalize_turn(
            user_message=user_message,
            final_message=final_msg,
            turn_messages=self.agent.messages[turn_start_index:],
            turn_id=turn_id,
            user_message_id=user_message_id,
            completion_state="partial",
        )

    def _can_deliver_interrupted_turn(self, contract: Any) -> bool:
        from ..runtime.async_resume import active_resume
        from ..tools.builtin.goal_checkpoint import goal_checkpoint_active

        return (
            not self.agent._abort_event.is_set()
            and not goal_checkpoint_active.get()
            and not getattr(self.agent, "_goal_queue_preparation", False)
            and not active_resume.get()
            and not getattr(self.agent, "_active_async_completion_receipt", None)
            and not _workflow_stage_uses_its_own_validation(self.agent)
            and contract is not None
            and contract.partial_result_policy == "return_partial_with_warnings"
            and not any(item.required and item.kind == "json" for item in contract.deliverables)
        )

    async def _deliver_interrupted_turn(
        self, *, user_message: str, user_msg: Message, turn_id: str, turn_start_index: int,
        contract: Any, reason: str, stage: str, draft: Message | None = None, skipped: int = 0,
        error: BaseException | None = None, pending_check: str = "",
    ) -> Message:
        from ..guard.deterministic_verifiers import verified_publication_links
        from ..runtime.evidence_ledger import EvidenceLedger
        from ..runtime.partial_delivery import STOP_LABELS, interruption_summary

        messages = self.agent.messages[turn_start_index:]
        ledger = EvidenceLedger.from_messages(messages, ordinary_source_review=True)
        links = verified_publication_links(contract, ledger, self.agent.workdir)
        browser = getattr(self, "_browser_loop", None)
        content, has_progress = interruption_summary(
            messages, ledger, reason=reason, stage=stage, publication_links=links,
            draft=draft.content if draft is not None else "", skipped=skipped, pending_check=pending_check,
            browser_receipts=browser.receipts if browser and browser.user_id == user_msg.id else None,
        )
        final = draft if draft is not None else Message(role="assistant", content=content,
                                                        id=self.agent._generate_id(), parent_id=user_msg.id)
        if draft is None:
            self.agent.messages.append(final)
        final.content = content
        final.metadata["partial_delivery"] = {"reason": reason, "stage": stage, "unexecuted": skipped}
        self.agent._last_proof_pack = {}
        self.agent._last_outcome_validation = {
            "verdict": "partial", "verification_status": "PARTIAL" if has_progress else "UNVERIFIED",
            "goal_status": "UNVERIFIED", "confidence": 0.0, "validator": "interrupted_delivery",
            "findings": [{"status": "unverified", "title": "最终结果未完成", "reason": STOP_LABELS[reason]}],
        }
        # Only record exception types, never response content, URL credentials or raw stack traces.
        cause = error.__cause__ if error else None
        self._append_session_event("turn.interrupted_delivery", payload={
            **final.metadata["partial_delivery"], "turn_id": turn_id,
            "error_type": type(error).__name__ if error else "",
            "transport_error_type": type(cause.__cause__ or cause).__name__ if cause else "",
        })
        return await self._finalize_turn(user_message=user_message, final_message=final,
            turn_messages=self.agent.messages[turn_start_index:], turn_id=turn_id,
            user_message_id=user_msg.id, completion_state=(
                "failed" if not has_progress and reason in {"model_connection", "model_timeout"} else "partial"))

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
        core = {"capability_catalog", "knowledge_search", "read", "glob", "grep", "inspect_file", "question", "task_wait", "process"}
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
        checkpoint = (result.metadata or {}).get('goal_checkpoint')
        stage = checkpoint.get('state') if isinstance(checkpoint, dict) else None
        if (tool_call.tool_name != 'goal_checkpoint' or result.error
                or stage not in {'complete', 'continue'}
                or not getattr(report, '_goal_checkpoint_prose', False)
                or report.metadata.get('output_budget_partial')):
            return None
        final = Message(role='assistant', content=report.content,
                        id=self.agent._generate_id(), parent_id=user_message_id,
                        metadata={key: report.metadata.pop(key) for key in ('goal_evidence', 'goal_evidence_malformed')
                                  if key in report.metadata})
        if stage == 'complete':
            final._goal_chat_candidate = True
        else:
            final.metadata['goal_stage_result'] = True
        # Keep the original tool call in history, but deliver its prose once.
        report.content = ''
        return final

    def _build_terminal_turn_response(self, result: ToolResult) -> str:
        """Public terminal message; diagnostic details stay in tool records."""
        metadata = dict(result.metadata or {})
        if metadata.get("outcome_unknown") and metadata.get("computer_audit"):
            return "电脑控制连接中断，无法确认刚才的操作是否生效。已停止操作，没有自动重试。"
        if metadata.get("computer_feedback_error") and metadata.get("computer_dispatched"):
            if metadata["computer_feedback_error"] == "screen_locked":
                return "已向应用发出操作，回读窗口时屏幕已锁定，无法确认结果。已停止操作，没有重复执行。"
            if metadata["computer_feedback_error"] == "navigation_unverified":
                return "已向应用发出操作，但无法核实当前页或选中的标签。已停止，未发送这张截图，也没有重复点击。"
            if metadata["computer_feedback_error"] == "visual_readout_unavailable":
                return "已向应用发出操作。回读窗口时截图识别失败，无法确认画面中的结果。已停止操作，没有重复执行。"
            return "已向应用发出操作，未能重新读取原窗口，暂时无法确认结果。已停止电脑控制，没有重复操作。"
        if result.error == "screen_locked" and metadata.get("computer_audit"):
            return "屏幕已锁定，这一步未执行。解锁后可重新发起操作。"
        if metadata.get("accepted_async"):
            if metadata.get("identifier_kind") == "local_acceptance_id":
                return _PUBLIC_QUEUE_RECEIPT
            return result.output or "任务已提交，结果出来后会继续处理。"
        if metadata.get("human_review_required"):
            return "这一步需要审核，审核完成后才能继续。"
        if str(metadata.get("status") or "") in {"blocked", "failed", "terminated"} or result.error or any(metadata.get(key) for key in (
            "browser_agent_required", "tool_call_limit_exceeded",
            "consecutive_tool_failure_limit_exceeded", "duplicate_retry_blocked",
        )):
            return self._build_human_terminal_fallback(result)
        return result.output or "抱歉，处理时遇到了一点问题，暂时没能完成。"

    def _build_terminal_turn_diagnostic(self, result: ToolResult) -> str:
        metadata = dict(result.metadata or {})
        if bool(metadata.get("accepted_async")):
            return result.output or "任务已异步受理，请使用返回编号后续查询。"

        if bool(metadata.get("browser_agent_required")):
            return "\n".join(
                [
                    "当前任务未完成。",
                    "阻塞原因: 构建模式不能直接调用 browser，本次浏览器并未执行。",
                    "下一步建议: 使用 task 工具并设置 subagent_type=agent-browser，"
                    "由专用 Browser Agent 在 Sandbox 中执行。",
                ]
            )

        if bool(metadata.get("tool_call_limit_exceeded")):
            limit = int(metadata.get("tool_call_limit", 0) or 0)
            return "\n".join(
                [
                    "当前任务未完成。",
                    f"阻塞原因: 本回合已达到工具调用上限（{limit} 次）。",
                    "下一步建议: 请检查前述错误后重新规划，避免继续试错。",
                ]
            )

        if bool(metadata.get("consecutive_tool_failure_limit_exceeded")):
            count = int(metadata.get("consecutive_tool_failures", 0) or 0)
            if tool_name := str(metadata.get("failed_task_tool_name") or ""):
                return (
                    f"抱歉，当前平台暂时无法完成这项任务。{tool_name} 已失败 {count} 次，"
                    "为避免反复报错，系统已停止自动尝试。请稍后重试；"
                    "如果问题持续存在，请联系管理员并提供本次任务记录。"
                )
            lines = [
                "当前任务未完成。",
                f"阻塞原因: 已连续发生 {count} 次工具调用失败，系统已停止继续试错。",
            ]
            if str(result.error or "").strip():
                lines.append(f"最后错误: {str(result.error or '').strip()[:1200]}")
            lines.append("下一步建议: 请调整方案、改用合适的子代理，或修复环境配置后重试。")
            return "\n".join(lines)

        review = metadata.get("retry_review")
        if bool(metadata.get("duplicate_retry_blocked")):
            summary = (
                str(review.get("summary", "") or "").strip()
                if isinstance(review, dict)
                else ""
            )
            next_step = (
                str(review.get("recommended_next_step", "") or "").strip()
                if isinstance(review, dict)
                else ""
            )
            lines = ["当前任务未完成。"]
            if summary:
                lines.append(f"阻塞原因: {summary}")
            elif str(result.error or "").strip():
                lines.append(f"阻塞原因: {str(result.error or '').strip()[:1200]}")
            if next_step:
                lines.append(f"下一步建议: {next_step}")
            else:
                lines.append("下一步建议: 停止原样重试，改为重新规划或明确报告当前阻塞。")
            return "\n".join(lines)

        if bool(metadata.get("human_review_required")):
            lines = ["当前任务未完成。", "原因: 当前操作需要人工审核后才能继续。"]
            if str(result.output or "").strip():
                lines.append(f"详情: {str(result.output or '').strip()[:1200]}")
            return "\n".join(lines)

        if str(result.error or "").strip():
            lines = ["当前任务未完成。"]
            lines.append(f"阻塞原因: {str(result.error or '').strip()[:1200]}")
            if str(result.output or "").strip() and str(result.output or "").strip() != str(result.error or "").strip():
                lines.append(f"详情: {str(result.output or '').strip()[:1200]}")
            return "\n".join(lines)

        return result.output or "任务已异步受理，请使用返回编号后续查询。"

    def _queue_terminal_summary_request(
        self,
        result: ToolResult,
        *,
        parent_id: str,
        try_alternative: bool = False,
    ) -> Message:
        """Ask the main model for one final, tool-free user-facing summary."""

        goal_stop = (result.metadata or {}).get("goal_tool_recovery_boundary")
        diagnostic = self._build_terminal_turn_diagnostic(result)
        guidance = (
            "这是目标模式的部分汇报：从本轮成功读取的记录中说明已查到的线索并附可核验来源，"
            "区分已读证据、未核对的题录和仍缺的原文。不要把工具故障说成需要用户补充信息。"
            if goal_stop else "保留已完成的工作，说明哪一步受阻和还缺什么。不要把技术故障说成用户未提供需求。"
            if (result.metadata or {}).get("goal_method_recovery_boundary") else
            "遇到技术故障只需简短致歉并说明暂未完成；具体诊断仅供开发者使用。"
        )
        message = Message(
            role="user",
            content=(
                "[INTERNAL TERMINAL SUMMARY REQUEST]\n"
                "工具执行已经停止，本回合不得再调用任何工具。请结合原始用户请求、"
                "已经完成的步骤和下面的内部诊断，直接给用户一段自然、简洁、可操作的"
                "最终回复。说明实际完成了什么、什么没有完成、错误造成的影响，以及一个"
                "最合适的下一步。不要照抄内部诊断，不要使用“当前任务未完成 / 阻塞原因 / "
                "最后错误 / 下一步建议”这套运行时模板，也不要声称未发生的成功。\n\n"
                "不要展示工具名、错误次数、参数、Schema、英文异常或内部路径。"
                f"{guidance}\n\n"
                "如果已有已验收的阶段产物，仍须交付其中能回答用户的有效结果，"
                "明确缺失部分；不要只返回错误或计划。未验收的推断不能当作已完成结果。\n"
                "可用的部分结果：" + json.dumps((result.metadata or {}).get("partial_result") or {}, ensure_ascii=False)[:14000] + "\n\n"
                f"内部诊断：\n{diagnostic[:2400]}"
            ) if not try_alternative else (
                "当前方法没有提供推进任务所需的结果。根据前面的实际回执，判断是对象没找到、"
                "工具能力不适用，还是输入不完整。只从当前提供的工具中选一个相关的只读方法，"
                "核对同一任务所需的对象或信息，不重复失败调用，不扩大权限。找到了新线索就用它推进原目标；"
                "没有合适方法就说明已完成什么、还缺什么，不把技术受阻当成用户需要决定的选项。"
            ),
            id=self.agent._generate_id(),
            parent_id=parent_id,
            metadata={"internal": True, "purpose": "goal_evidence_replan" if try_alternative else "terminal_summary"},
        )
        setattr(message, "_internal", True)
        setattr(message, "_hide_from_frontend", True)
        self.agent.messages.append(message)
        return message

    @staticmethod
    def _build_human_terminal_fallback(result: ToolResult) -> str:
        """Do not leak internal exceptions through the deterministic fallback."""
        if (result.metadata or {}).get("gui_refused_rounds"):
            return "连续三轮界面操作均在执行前被拒绝。已停止重复尝试并保留之前的进度，未确认任务完成。"
        if (result.metadata or {}).get("goal_tool_recovery_boundary"):
            return "证据读取连续失败，已停止本轮自动尝试。已有检索记录保留；关键来源尚未核实，目标未完成。"
        if (result.metadata or {}).get("goal_method_recovery_boundary"):
            return "当前步骤未能推进，在现有权限和预算内没有可继续尝试的方法。已有工作已保留，目标未完成。"
        partial = (result.metadata or {}).get("partial_result") or {}
        completed = partial.get("completed_stages") or []
        if completed:
            progress = "、".join(str(stage.get("label") or "已完成步骤") for stage in completed)
            return f"已完成：{progress}。已有结果已保留。\n\n抱歉，后续处理遇到了一点问题，剩余结果暂时未能生成。"
        return "抱歉，处理时遇到了一点问题，暂时没能完成。你可以稍后再试。"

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
        content = self._append_downloaded_pdf_paths(
            self._build_human_terminal_fallback(result),
            turn_start_index=turn_start_index,
            contract=contract,
        )
        final_msg = Message(
            role="assistant",
            content=content,
            id=self.agent._generate_id(),
            parent_id=parent_id,
        )
        self.agent.messages.append(final_msg)
        self.agent._last_outcome_status = "blocked"
        self.agent._last_outcome_validation = {
            "verdict": "blocked",
            "failed_criteria": ["tool execution stopped before completion"],
            "warnings": (
                [str(synthesis_error)[:1000]] if synthesis_error is not None else []
            ),
            "validator": "terminal_summary_fallback",
        }
        return await self._finalize_turn(
            user_message=user_message,
            final_message=final_msg,
            turn_messages=self.agent.messages[turn_start_index:],
            turn_id=turn_id,
            user_message_id=user_message_id,
            completion_state="blocked",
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
        metadata = dict(result.metadata or {})
        # 工具可显式选择按错误签名进行有限纠正；未声明的工具保持原有策略。
        if result.error and metadata.get("retryable") is True and not metadata.get("terminal_tool_error"):
            from ..runtime.tool_arguments import _tool_schema, allow_tool_correction
            from ..tools.registry import ToolRegistry
            schema = _tool_schema(ToolRegistry.get(tool_call.tool_name)) or {}
            if schema.get("x-tcode-correction-policy") == "distinct-errors-v1":
                states = getattr(self, "_tool_correction_states", {})
                counts = states.setdefault(turn_start_index, {})
                self._tool_correction_states = {turn_start_index: counts}
                if not allow_tool_correction(counts, tool_call.tool_name,
                                             str((tool_call.arguments or {}).get("slot") or ""), str(result.error)):
                    metadata.update(should_end_turn=True, tool_loop_terminal=True,
                                    correction_budget_exhausted=True)
        deterministic_browser_failure = bool(
            metadata.get("browser_agent_required")
            or metadata.get("runner_required")
            or (
                tool_call.tool_name == "browser"
                and metadata.get("sandbox_required")
            )
        )
        explicitly_non_retryable = (
            (
                metadata.get("retryable") is False
                and not bool(metadata.get("permission_denied"))
            )
            or bool(metadata.get("terminal_tool_error"))
        )
        if bool(metadata.get("permission_denied")):
            # A denied tool never executes, but the failed action must be
            # returned to the model so it can summarize prior progress or use
            # an allowed alternative.  The consecutive-failure guard below
            # still prevents repeated denied calls from looping forever.
            metadata["should_end_turn"] = False
            metadata["tool_loop_terminal"] = False
        if str(result.error or "").strip() and (
            deterministic_browser_failure
            or explicitly_non_retryable
            or bool(metadata.get("duplicate_retry_blocked"))
        ):
            metadata["should_end_turn"] = True
            metadata["tool_loop_terminal"] = True

        recovery = dict(metadata.get("recovery") or {})
        recovery_limit = int(recovery.get("max_attempts") or 0)
        if is_computer_tool(tool_call.tool_name):
            chains = getattr(self, "_computer_recovery_chains", None)
            if not isinstance(chains, dict):
                chains = {}
                self._computer_recovery_chains = chains
            chain = dict(chains.get(turn_start_index) or {"attempts": 0})
            operation = computer_operation(tool_call.tool_name, tool_call.arguments)
            if str(result.error or "").strip() and recovery.get("action") == "observe_then_replan":
                observation_refusal = str(result.error or "") == "recovery_observe_required" or (
                    bool(metadata.get("computer_argument_rejected")) and bool(metadata.get("execution_skipped"))
                )
                # Host refused before dispatch: allow one correction to the
                # required read, not a second write attempt or an automatic replay.
                counter = "observation_refusals" if observation_refusal else "attempts"
                chain[counter] = int(chain.get(counter) or 0) + 1
                chain["awaiting_observe"] = True
                chain["target_ref"] = str((tool_call.arguments or {}).get("target_ref") or "")
                if bool(metadata.get("known_action_receipt")):
                    validation_key = str(metadata.get("computer_action_signature") or "")
                    if not validation_key:
                        action_args = {key: value for key, value in (tool_call.arguments or {}).items()
                            if key not in {"observation_ref", "authorization"}}
                        validation_key = hashlib.sha256(json.dumps(action_args, sort_keys=True).encode()).hexdigest()
                    if chain.get("validation_key") != validation_key:
                        chain["validation_rounds"] = 0
                    chain["validation_key"] = validation_key
                    chain["validation_rounds"] = int(chain.get("validation_rounds") or 0) + 1
                chains[turn_start_index] = chain
                metadata["computer_recovery_attempt"] = chain["attempts"]
                validation_limit = int(recovery.get("max_validation_rounds") or 0)
                validation_exhausted = bool(
                    validation_limit
                    and int(chain.get("validation_rounds") or 0) >= validation_limit
                )
                if (recovery_limit and chain["attempts"] >= recovery_limit) or validation_exhausted or int(chain.get("observation_refusals") or 0) >= 2:
                    metadata["should_end_turn"] = True
                    metadata["tool_loop_terminal"] = True
                    metadata["computer_recovery_limit_exceeded"] = True
            elif not result.error and (operation == "observe" or metadata.get("computer_observation") or metadata.get("computer_discovery")):
                observed = dict((metadata.get("computer_observation") or metadata).get("computer") or {})
                target_ref = str(observed.get("target_ref") or (tool_call.arguments or {}).get("target_ref") or "")
                observation_ref = str(observed.get("observation_ref") or "")
                fresh_for_target = bool(
                    chain.get("awaiting_observe")
                    and target_ref
                    and target_ref == str(chain.get("target_ref") or "")
                    and observation_ref
                    and observation_ref != str(chain.get("observation_ref") or "")
                )
                chain["awaiting_observe"] = not fresh_for_target
                if fresh_for_target:
                    chain["attempts"] = 0
                    chain["observation_refusals"] = 0
                    chain["observation_ref"] = observation_ref
                chains[turn_start_index] = chain
                metadata["computer_recovery_attempt"] = int(chain.get("attempts") or 0)
            elif not str(result.error or "").strip():
                chains.pop(turn_start_index, None)

        loop_guard.apply_failure_limit(
            metadata,
            tool_name=tool_call.tool_name,
            error=result.error,
            failure_limit=self._max_consecutive_tool_failures(),
            consecutive_failures=consecutive_failures,
            previous_failures=lambda: self._matching_failed_tool_calls(
                tool_call, turn_start_index=turn_start_index,
            ),
        )

        result.metadata = metadata
        tool_call.metadata = dict(metadata)
        return result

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
        normalized = str(message_id or "").strip()
        if not normalized:
            return None
        for message in reversed(list(getattr(self.agent, "messages", []) or [])):
            if str(getattr(message, "id", "") or "").strip() == normalized:
                return message
        return None

    def _consume_research_route_metadata(self, content: str, *, turn_id: str) -> str:
        """Strip the internal route block before any Message can be created."""
        expected = str(
            getattr(self.agent, "_research_route_prompt_expected_turn_id", "") or ""
        ).strip()
        if not expected or expected != str(turn_id or "").strip():
            return str(content or "")
        try:
            from ..research import ResearchRouteEnvelopeParser

            extraction = ResearchRouteEnvelopeParser.extract(content)
            self.agent._pending_research_route_envelope = {
                "turn_id": expected,
                "payload": extraction.payload,
                "found": extraction.found,
                "error": extraction.error,
            }
            return extraction.visible_content
        except Exception:
            # If parsing itself fails, remove a dangling internal block rather
            # than risk displaying it. The route will fall back separately.
            marker = "<tcode-research-route>"
            text = str(content or "")
            position = text.lower().find(marker)
            self.agent._pending_research_route_envelope = {
                "turn_id": expected,
                "payload": None,
                "found": position >= 0,
                "error": "route_parser_failed",
            }
            return text[:position].rstrip() if position >= 0 else text

    def _record_research_fallback_usage(self, response: Any) -> None:
        usage_value = getattr(response, "usage", None)
        total = getattr(self.agent, "total_usage", None)
        if not usage_value or total is None:
            return
        try:
            usage = Usage(**normalize_usage(usage_value))
            total.prompt_tokens += usage.prompt_tokens
            total.completion_tokens += usage.completion_tokens
            total.total_tokens += usage.total_tokens
        except Exception:
            pass

    async def _capture_research_turn_route(
        self,
        *,
        user_message: str,
        turn_id: str,
        allow_model_fallback: bool = True,
    ) -> Optional[Any]:
        """Persist one route per Turn without allowing failures to affect chat."""
        normalized_turn = str(turn_id or "").strip()
        if not normalized_turn or normalized_turn == str(
            getattr(self.agent, "_research_route_committed_turn_id", "") or ""
        ):
            return None
        try:
            session = await self._turn_session()
            if session is None or str(getattr(session, "parent_id", "") or "").strip():
                return None
            metadata = dict(getattr(session, "metadata", {}) or {})
            owner = {
                "tenant_id": str(
                    getattr(session, "tenant_id", "")
                    or metadata.get("tenant_id")
                    or ""
                ).strip(),
                "user_id": str(
                    getattr(session, "user_id", "") or metadata.get("user_id") or ""
                ).strip(),
                "workspace_id": str(
                    getattr(session, "workspace_id", "")
                    or metadata.get("workspace_id")
                    or ""
                ).strip(),
            }
            if not all(owner.values()):
                return None
            workdir = self._event_workdir(session)
            from ..providers.base import ChatMessage
            from ..research import (
                ResearchRouteEnvelopeParser,
                ResearchTurnRouter,
                load_research_settings,
                selected_asset_ids,
            )

            settings = load_research_settings()
            if not settings.routing_active:
                return None
            router = ResearchTurnRouter(
                **owner,
                workdir=workdir,
                settings=settings,
                pinned_asset_ids=selected_asset_ids(
                    metadata.get("research_context")
                ),
            )
            pending = dict(
                getattr(self.agent, "_pending_research_route_envelope", {}) or {}
            )
            payload = (
                pending.get("payload")
                if str(pending.get("turn_id") or "") == normalized_turn
                and isinstance(pending.get("payload"), dict)
                else None
            )
            decision_source = "deterministic"
            if payload is not None:
                try:
                    proposal = router.proposal_from_payload(payload)
                    decision_source = "agent"
                except Exception:
                    proposal = router.deterministic_proposal(user_message)
            else:
                proposal = router.deterministic_proposal(user_message)

            if (
                allow_model_fallback
                and router.should_model_fallback(proposal)
            ):
                calls = dict(
                    getattr(self.agent, "_research_route_model_fallback_calls", {}) or {}
                )
                if int(calls.get(normalized_turn, 0) or 0) < 1:
                    calls[normalized_turn] = 1
                    self.agent._research_route_model_fallback_calls = calls
                    try:
                        fallback_messages = [
                            ChatMessage(role=item["role"], content=item["content"])
                            for item in router.fallback_prompt(user_message)
                        ]
                        response = await asyncio.wait_for(
                            self.agent.provider.chat(
                                messages=fallback_messages,
                                tools=None,
                                temperature=0,
                                max_tokens=300,
                            ),
                            timeout=float(settings.routing_fallback_timeout_seconds),
                        )
                        self._record_research_fallback_usage(response)
                        fallback_payload = ResearchRouteEnvelopeParser.parse_bare_json(
                            str(getattr(response, "content", "") or "")
                        )
                        if fallback_payload is None:
                            raise ValueError("model fallback did not return JSON")
                        proposal = router.proposal_from_payload(fallback_payload)
                        decision_source = "model_fallback"
                    except Exception:
                        proposal = router.fallback_failure_proposal(
                            "model_fallback_failed",
                            base=proposal,
                        )
                        decision_source = "model_fallback"

            route, created = router.persist(
                normalized_turn,
                proposal,
                decision_source=decision_source,
            )
            self.agent._research_route_committed_turn_id = normalized_turn
            self.agent._last_research_turn_route = route.to_dict()
            self.agent._pending_research_route_envelope = {}
            self._append_session_event(
                "research.route",
                payload={
                    "turn_id": normalized_turn,
                    "route_id": route.route_id,
                    "routing_state": route.routing_state,
                    "durability": route.durability,
                    "research_ids": route.research_ids,
                    "imported_scope_ref_count": len(route.imported_scope_refs),
                    "decision_source": route.decision_source,
                    "confidence": route.confidence,
                    "reason_code": route.reason_code,
                    "created": created,
                    "model_fallback_calls": int(
                        getattr(
                            self.agent,
                            "_research_route_model_fallback_calls",
                            {},
                        ).get(normalized_turn, 0)
                    ),
                },
                metadata={"internal": True},
                session=session,
            )
            return route
        except Exception:
            return None

    def _append_research_message_event(
        self,
        message_id: str,
        *,
        turn_id: str,
        trace_id: str,
        session: Any,
        parent_event_id: str = "",
    ) -> Optional[Any]:
        message = self._research_message_by_id(message_id)
        if message is None:
            return None
        try:
            from ..research import ResearchEventInput, ResearchEventSink

            role = str(getattr(message, "role", "") or "system").strip().lower()
            actor_type = "agent" if role == "assistant" else role
            if actor_type not in {"user", "agent", "tool", "system"}:
                actor_type = "system"
            tool_calls = []
            for tool_call in list(getattr(message, "tool_calls", []) or []):
                state_obj = getattr(tool_call, "state", None)
                tool_calls.append(
                    {
                        "tool_name": str(getattr(tool_call, "tool_name", "") or ""),
                        "call_id": str(getattr(tool_call, "call_id", "") or ""),
                        "state": str(getattr(state_obj, "value", state_obj) or ""),
                    }
                )
            return ResearchEventSink.append(
                ResearchEventInput(
                    event_type="message.created",
                    tenant_id=str(getattr(session, "tenant_id", "") or ""),
                    user_id=str(getattr(session, "user_id", "") or ""),
                    workspace_id=str(getattr(session, "workspace_id", "") or ""),
                    session_id=str(getattr(session, "id", "") or ""),
                    turn_id=turn_id,
                    trace_id=trace_id,
                    parent_event_id=parent_event_id,
                    actor_type=actor_type,
                    actor_id=(
                        str(getattr(self.agent.agent_info, "name", "") or "")
                        if actor_type == "agent"
                        else str(getattr(session, "user_id", "") or "")
                    ),
                    source_kind="session_message",
                    source_id=str(getattr(message, "id", "") or ""),
                    source_ref=(
                        f"session:{getattr(session, 'id', '')}/message:"
                        f"{getattr(message, 'id', '')}"
                    ),
                    payload={
                        "role": role,
                        "content_preview": str(getattr(message, "content", "") or ""),
                        "parent_id": str(getattr(message, "parent_id", "") or ""),
                        "finish": getattr(message, "finish", None),
                        "error_preview": str(getattr(message, "error", "") or ""),
                        "tool_calls": tool_calls,
                        "internal": bool(getattr(message, "_internal", False)),
                    },
                    privacy_state="private",
                ),
                workdir=self._event_workdir(session),
            )
        except Exception:
            return None

    def _append_research_turn_snapshot(
        self,
        snapshot: dict[str, Any],
        *,
        terminal: bool,
        session: Any,
    ) -> None:
        try:
            from ..research import (
                ResearchEventInput,
                ResearchEventSink,
                trace_id_for_turn,
            )

            turn_id = str(snapshot.get("turn_id", "") or "")
            session_id = str(getattr(session, "id", "") or "")
            trace_id = str(
                getattr(self.agent, "_active_research_trace_id", "")
                or trace_id_for_turn(session_id, turn_id)
            )
            user_event = self._append_research_message_event(
                str(snapshot.get("user_message_id", "") or ""),
                turn_id=turn_id,
                trace_id=trace_id,
                session=session,
            )
            parent_event_id = str(getattr(user_event, "event_id", "") or "")
            assistant_ids = [
                str(snapshot.get("assistant_message_id", "") or ""),
                str(snapshot.get("final_message_id", "") or ""),
            ]
            seen_message_ids: set[str] = set()
            for message_id in assistant_ids:
                if not message_id or message_id in seen_message_ids:
                    continue
                seen_message_ids.add(message_id)
                self._append_research_message_event(
                    message_id,
                    turn_id=turn_id,
                    trace_id=trace_id,
                    session=session,
                    parent_event_id=parent_event_id,
                )

            state = str(snapshot.get("state", "") or "").strip().lower()
            event_type = ""
            if state == "preparing":
                event_type = "turn.started"
            elif terminal:
                if state in {"completed", "partial", "blocked"}:
                    event_type = "turn.completed"
                elif state == "cancelled":
                    event_type = "turn.cancelled"
                else:
                    event_type = "turn.failed"
            if not event_type:
                return

            ResearchEventSink.append(
                ResearchEventInput(
                    event_type=event_type,
                    tenant_id=str(getattr(session, "tenant_id", "") or ""),
                    user_id=str(getattr(session, "user_id", "") or ""),
                    workspace_id=str(getattr(session, "workspace_id", "") or ""),
                    session_id=session_id,
                    turn_id=turn_id,
                    trace_id=trace_id,
                    parent_event_id=parent_event_id,
                    actor_type="agent" if terminal else "user",
                    actor_id=(
                        str(getattr(self.agent.agent_info, "name", "") or "")
                        if terminal
                        else str(getattr(session, "user_id", "") or "")
                    ),
                    source_kind="agent_turn",
                    source_id=turn_id,
                    source_ref=f"session:{session_id}/turn:{turn_id}",
                    payload=snapshot,
                    privacy_state="private",
                    stable_state_version=event_type,
                ),
                workdir=self._event_workdir(session),
            )
        except Exception:
            pass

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

        existing_active = metadata.get(TURN_STATE_METADATA_KEY)
        if isinstance(existing_active, dict):
            user_message_id = user_message_id or str(
                existing_active.get("user_message_id", "") or ""
            )
            assistant_message_id = assistant_message_id or str(
                existing_active.get("assistant_message_id", "") or ""
            )
            if iteration is None and existing_active.get("iteration") is not None:
                try:
                    iteration = int(existing_active.get("iteration"))
                except Exception:
                    iteration = None
            preserve_pending = normalized_state.startswith("waiting_")
            if preserve_pending:
                if pending_tool_call is None and isinstance(
                    existing_active.get("pending_tool_call"), dict
                ):
                    pending_tool_call = dict(existing_active.get("pending_tool_call") or {})
                if pending_tool_calls is None and isinstance(
                    existing_active.get("pending_tool_calls"), list
                ):
                    pending_tool_calls = list(existing_active.get("pending_tool_calls") or [])

        snapshot: dict[str, Any] = {
            "turn_id": str(turn_id or ""),
            "state": normalized_state,
            "agent": str(getattr(self.agent.agent_info, "name", "") or ""),
            "session_id": str(getattr(self.agent, "session_id", "") or ""),
            "user_message_id": str(user_message_id or ""),
            "assistant_message_id": str(assistant_message_id or ""),
            "final_message_id": str(final_message_id or ""),
            "iteration": iteration,
            "message_count": len(getattr(self.agent, "messages", []) or []),
            "updated_at": self.agent._current_time(),
        }
        if pending_tool_call is not None:
            snapshot["pending_tool_call"] = (
                dict(pending_tool_call)
                if isinstance(pending_tool_call, dict)
                else self._tool_call_snapshot(pending_tool_call)
            )
        if pending_tool_calls is not None:
            snapshot["pending_tool_calls"] = [
                dict(item) if isinstance(item, dict) else self._tool_call_snapshot(item)
                for item in pending_tool_calls
            ]
        if extra:
            snapshot["extra"] = dict(extra)
        if error:
            snapshot["error"] = str(error)[:2000]

        terminal = snapshot["state"] in TERMINAL_TURN_STATES or clear_active
        if normalized_state in TERMINAL_TURN_STATES and user_message_id:
            for message in reversed(self.agent.messages):
                if message.id == user_message_id and message.role == "user":
                    message.metadata = {**(message.metadata or {}), "outcome_status": normalized_state}
                    if normalized_state in {"interrupted", "cancelled"}:
                        message.metadata["turn_interruption"] = {
                            "turn_id": turn_id, "state": normalized_state,
                        }
                    break
        if terminal:
            metadata[LAST_TURN_METADATA_KEY] = snapshot
            metadata.pop(TURN_STATE_METADATA_KEY, None)
        else:
            metadata[TURN_STATE_METADATA_KEY] = snapshot

        saved = False
        try:
            session.metadata = metadata
            session.messages = list(getattr(self.agent, "messages", []) or [])
            from ..session.manager import SessionManager

            update_coro = SessionManager.update(
                session.id, agent_snapshot=True,
                metadata=metadata,
                metadata_keys=(TURN_STATE_METADATA_KEY, LAST_TURN_METADATA_KEY) if terminal else (TURN_STATE_METADATA_KEY,),
                messages=list(getattr(self.agent, "messages", []) or []),
                related_events=[
                    {
                        "event_type": "turn.state",
                        "payload": snapshot,
                        "metadata": {"terminal": terminal},
                        "causation_id": str(turn_id or ""),
                        "idempotency_key": (
                            "turn-state:"
                            + hashlib.sha256(
                                json.dumps(
                                    snapshot,
                                    ensure_ascii=False,
                                    sort_keys=True,
                                    separators=(",", ":"),
                                ).encode("utf-8")
                            ).hexdigest()
                        ),
                    }
                ],
            )
            timeout_seconds = self._session_persistence_timeout_seconds()
            if timeout_seconds > 0:
                saved = await asyncio.wait_for(update_coro, timeout=timeout_seconds)
            else:
                saved = await update_coro
            if required and not saved:
                raise RuntimeError("Session checkpoint was not committed")
            self._append_research_turn_snapshot(
                snapshot,
                terminal=terminal,
                session=session,
            )
            if terminal:
                self.agent._active_research_turn_id = ""
                self.agent._active_research_trace_id = ""
        except Exception as exc:
            if required and not saved:
                raise RuntimeError("无法保存并行任务的恢复点，已停止后续操作。") from exc

        port = getattr(self.agent, "_guidance_port", None)
        owner_id = str(getattr(self.agent, "_guidance_owner_id", "") or "")
        if port is not None and owner_id and turn_id:
            try:
                if terminal:
                    await port.clear_turn_owner(
                        session_id=str(getattr(self.agent, "session_id", "") or ""),
                        turn_id=turn_id,
                        owner_id=owner_id,
                    )
                    self._active_guidance_turn_id = ""
                else:
                    await port.heartbeat_turn_owner(
                        session_id=str(getattr(self.agent, "session_id", "") or ""),
                        turn_id=turn_id,
                        owner_id=owner_id,
                        phase=normalized_state,
                        stream_epoch=int(
                            getattr(self.agent, "_guidance_stream_epoch", 0) or 0
                        ),
                    )
            except Exception:
                pass

    async def _persist_completion_fence(self, *, turn_id: str) -> None:
        """Mirror the durable SQLite fence into Session metadata for recovery."""

        session = await self._turn_session()
        if session is None:
            return
        metadata = dict(getattr(session, "metadata", {}) or {})
        active = dict(metadata.get(TURN_STATE_METADATA_KEY) or {})
        if str(active.get("turn_id") or "") != str(turn_id or ""):
            return
        active["completion_fenced"] = True
        active["updated_at"] = self.agent._current_time()
        metadata[TURN_STATE_METADATA_KEY] = active
        try:
            from ..session.manager import SessionManager

            session.metadata = metadata
            await SessionManager.update(session.id, agent_snapshot=True, metadata=metadata,
                                        metadata_keys=(TURN_STATE_METADATA_KEY,))
        except Exception:
            pass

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
        """写入被中断工具的合成结果，并关闭对应的统一运行时记录。"""

        tool_call.state = ToolState.INTERRUPTED
        tool_call.error = None
        tool_call.output = ""
        tool_call.end_time = self.agent._current_time()
        metadata = dict(getattr(tool_call, "metadata", {}) or {})
        metadata.update(
            {
                "synthetic": True,
                "interrupted": True,
                "side_effect_state": str(
                    metadata.get("side_effect_state") or "possible"
                ),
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

        tool_result_msg = Message(
            role="tool",
            content=reason,
            id=self.agent._generate_id(),
            parent_id=parent_id,
        )
        tool_result_msg.tool_calls = [tool_call]
        self.agent.messages.append(tool_result_msg)
        self._close_interrupted_tool_runtime(tool_call, reason=reason)
        self._append_session_event(
            "tool.result.synthetic",
            payload={
                "reason": reason,
                "parent_id": parent_id,
                "tool_result_message_id": tool_result_msg.id,
                "tool_call": self._tool_call_snapshot(tool_call),
            },
            metadata={"interrupted": True},
        )
        return tool_result_msg

    def _append_skipped_tool_result(
        self,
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
        tool_call.end_time = self.agent._current_time()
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
        result_message = Message(
            role="tool",
            content=reason,
            id=self.agent._generate_id(),
            parent_id=parent_id,
        )
        result_message.tool_calls = [tool_call]
        self.agent.messages.append(result_message)
        self._close_interrupted_tool_runtime(tool_call, reason=reason)
        self._append_session_event(
            "tool.result.synthetic",
            payload={
                "reason": reason,
                "parent_id": parent_id,
                "tool_result_message_id": result_message.id,
                "tool_call": self._tool_call_snapshot(tool_call),
                "guidance_ids": list(guidance_ids),
            },
            metadata={"skipped": True},
        )
        return result_message

    def _neutralize_superseded_turn_evidence(
        self,
        *,
        user_message_id: str,
        guidance_ids: list[str],
    ) -> int:
        """Keep old-goal tool history auditable without counting it for a replacement."""

        started = not bool(str(user_message_id or "").strip())
        changed = 0
        for message in list(getattr(self.agent, "messages", []) or []):
            if str(getattr(message, "id", "") or "") == str(user_message_id or ""):
                started = True
                continue
            if not started:
                continue
            for tool_call in list(getattr(message, "tool_calls", []) or []):
                metadata = dict(getattr(tool_call, "metadata", {}) or {})
                existing_guidance_ids = [
                    str(value or "").strip()
                    for value in list(metadata.get("guidance_ids") or [])
                    if str(value or "").strip()
                ]
                metadata.update(
                    {
                        "superseded_by_guidance": True,
                        "semantic_disposition": "superseded_neutral",
                        "guidance_ids": list(
                            dict.fromkeys(existing_guidance_ids + list(guidance_ids))
                        ),
                    }
                )
                tool_call.metadata = metadata
                changed += 1
        return changed

    async def _claim_pending_guidance(
        self,
        *,
        turn_id: str,
        safe_point: Any,
    ) -> list[Any]:
        port = getattr(self.agent, "_guidance_port", None)
        owner_id = str(getattr(self.agent, "_guidance_owner_id", "") or "")
        if port is None or not owner_id:
            return []
        return await port.claim_for_turn(
            session_id=str(getattr(self.agent, "session_id", "") or ""),
            turn_id=turn_id,
            owner_id=owner_id,
            safe_point=safe_point,
        )

    @staticmethod
    def _guidance_tool_disposition(tool_call: Optional[ToolCall]) -> dict[str, str]:
        if tool_call is None:
            return {}
        metadata = tool_call.metadata or {}
        if metadata.get("detached"):
            outcome = "background_continues"
        elif metadata.get("interrupt_confirmed") is True:
            outcome = "stop_confirmed"
        elif tool_call.state is ToolState.INTERRUPTED:
            outcome = "stop_unconfirmed"
        else:
            outcome = "returned"
        return {
            "tool": tool_call.tool_name,
            "outcome": outcome,
            "side_effects": str(metadata.get("side_effect_state") or ""),
        }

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
        if not items:
            return contract, []
        port = getattr(self.agent, "_guidance_port", None)
        if port is None:
            return contract, []
        applying = await port.mark_applying(items=items)
        guidance_ids = [item.id for item in applying]
        emitted: list[Message] = []
        try:
            for tool_call in list(pending_tool_calls or []):
                if getattr(tool_call, "state", None) is not ToolState.PENDING:
                    continue
                if self._has_tool_result_for_call(tool_call.call_id):
                    continue
                emitted.append(
                    self._append_skipped_tool_result(
                        tool_call,
                        parent_id=assistant_message_id,
                        guidance_ids=guidance_ids,
                    )
                )

            from ..task.outcome_contract import OutcomeContract
            from ..task.outcome_planner import OutcomePlan
            from ..task.outcome_revision import invalidate_superseded_message_verifications

            revised_contract = contract
            revised_plan = getattr(self.agent, "_active_outcome_plan", None)
            applied_revisions: list[dict[str, Any]] = []
            handoff = {
                "previous_tool": self._guidance_tool_disposition(previous_tool_call),
                "skipped_tool_count": len(emitted),
            }
            for item in applying:
                if isinstance(item.outcome_contract, dict):
                    old_contract = revised_contract
                    revision_payload = dict(item.contract_revision or {})
                    revised_contract = OutcomeContract.compile(
                        item.message,
                        supplied=item.outcome_contract,
                    )
                    relationship = str(
                        revision_payload.get("relationship") or ""
                    ).strip().lower()
                    classification = str(
                        revision_payload.get("classification") or ""
                    ).strip().upper()
                    if (
                        relationship in {"replace", "weaken"}
                        or classification == "GOAL_REPLACEMENT"
                    ):
                        self._neutralize_superseded_turn_evidence(
                            user_message_id=user_message_id,
                            guidance_ids=[item.id],
                        )
                    if old_contract is not None:
                        invalidate_superseded_message_verifications(
                            self.agent.messages,
                            contract_id=str(getattr(old_contract, "contract_id", "") or ""),
                            contract_version=int(getattr(old_contract, "version", 0) or 0),
                            superseding_contract=revised_contract,
                        )
                        superseded = dict(
                            getattr(self.agent, "_superseded_outcome_contracts", {}) or {}
                        )
                        superseded[
                            (
                                str(getattr(old_contract, "contract_id", "") or ""),
                                int(getattr(old_contract, "version", 0) or 0),
                            )
                        ] = {
                            "contract_version": revised_contract.version,
                            "contract_id": revised_contract.contract_id,
                            "goal_id": revised_contract.goal_id,
                            "classification": str(
                                (item.contract_revision or {}).get("classification") or ""
                            ),
                        }
                        self.agent._superseded_outcome_contracts = dict(
                            list(superseded.items())[-64:]
                        )
                    proof_rank = {
                        "P0": 0,
                        "P1": 1,
                        "P2": 2,
                        "P3": 3,
                        "P4": 4,
                    }.get(revised_contract.required_proof_level, 0)
                    level = (
                        "V3"
                        if revised_contract.risk_level in {"high", "critical"}
                        or proof_rank >= 3
                        else "V2"
                        if proof_rank >= 2
                        else "V1"
                    )
                    expected_targets = tuple(
                        str(artifact.get("path") or "").strip()
                        for criterion in revised_contract.success_criteria
                        for artifact in criterion.expected_artifacts
                        if str(artifact.get("path") or "").strip()
                    )
                    try:
                        revision_confidence = max(
                            0.0,
                            min(
                                1.0,
                                float(revision_payload.get("confidence") or 0.0),
                            ),
                        )
                    except (TypeError, ValueError):
                        revision_confidence = 0.0
                    revised_plan = OutcomePlan(
                        contract=revised_contract,
                        level=level,
                        source="runtime_guidance",
                        reason_code=str(
                            revision_payload.get("reason")
                            or "runtime_guidance_contract_revision"
                        ),
                        formal_verification=(
                            revised_contract.compatibility_mode == "native_v2"
                        ),
                        confidence=revision_confidence,
                        targets=expected_targets,
                    )
                    applied_revisions.append(
                        {
                            "guidance_id": item.id,
                            "base_contract_id": str(
                                getattr(old_contract, "contract_id", "") or ""
                            ),
                            "base_contract_version": int(
                                getattr(old_contract, "version", 0) or 0
                            ),
                            "contract_id": revised_contract.contract_id,
                            "contract_version": revised_contract.version,
                            "goal_id": revised_contract.goal_id,
                            "classification": str(
                                revision_payload.get("classification") or ""
                            ),
                        }
                    )
                guidance_message = Message(
                    role="user",
                    content=item.message,
                    id=self.agent._generate_id(),
                    metadata={
                        "guidance_handoff": handoff,
                        "guidance": {
                            "id": item.id,
                            "sequence": item.sequence,
                            "mode": item.mode.value,
                            "target_turn_id": turn_id,
                            "applied_safe_point": item.claimed_safe_point,
                            "contract_revision_id": str(
                                (item.contract_revision or {}).get("revision_id") or ""
                            ),
                        }
                    },
                )
                self.agent.messages.append(guidance_message)
                emitted.append(guidance_message)

            self.agent._active_outcome_contract = revised_contract
            self.agent._last_outcome_contract = revised_contract.to_dict()
            if revised_plan is not None:
                self.agent._active_outcome_plan = revised_plan
                self.agent._last_outcome_plan = revised_plan.to_dict()
            await self._persist_turn_state(
                turn_id=turn_id,
                state="guidance_applying",
                user_message_id=user_message_id,
                assistant_message_id=assistant_message_id,
                iteration=iteration,
                pending_tool_calls=pending_tool_calls,
                extra={
                    "guidance_ids": guidance_ids,
                    "last_applied_guidance_sequence": max(
                        item.sequence for item in applying
                    ),
                    "outcome_contract_revisions": applied_revisions,
                },
            )
            await port.mark_applied(items=applying, effect="replanned")
            return revised_contract, emitted
        except Exception as exc:
            for item in applying:
                try:
                    await port.mark_failed(
                        item=item,
                        failure_code="apply_failed",
                        failure_detail=str(exc),
                    )
                except Exception:
                    pass
            raise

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
        items = await self._claim_pending_guidance(
            turn_id=turn_id,
            safe_point=safe_point,
        )
        return await self._apply_claimed_guidance(
            items=items,
            turn_id=turn_id,
            user_message_id=user_message_id,
            iteration=iteration,
            contract=contract,
            pending_tool_calls=pending_tool_calls,
            assistant_message_id=assistant_message_id,
            previous_tool_call=previous_tool_call,
        )

    def _close_interrupted_tool_runtime(
        self,
        tool_call: ToolCall,
        *,
        reason: str,
    ) -> None:
        """把未返回结果的 Agent Tool Runtime 转为 cancelled，防止前端残留运行中。"""

        try:
            from ..runtime.task_runtime import (
                TaskRuntimeStore,
                task_runtime_id_for_tool_call,
            )

            session_id = str(getattr(self.agent, "session_id", "") or "").strip()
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
                    "reason": (
                        "guidance_superseded" if skipped else "guidance_interrupted"
                    ),
                    "interruption_reason": str(reason or "")[:1200],
                    "side_effect_state": str(
                        tool_metadata.get("side_effect_state")
                        or ("none" if skipped else "possible")
                    ),
                    "guidance_ids": list(tool_metadata.get("guidance_ids") or []),
                    "superseded_by_guidance": bool(
                        tool_metadata.get("superseded_by_guidance")
                    ),
                    "semantic_disposition": str(
                        tool_metadata.get("semantic_disposition") or ""
                    ),
                },
                workdir=str(getattr(self.agent, "workdir", "") or "").strip() or None,
            )
        except Exception:
            return

    async def _runtime_task_for_tool_snapshot(
        self,
        snapshot: dict[str, Any],
    ) -> Optional[dict[str, Any]]:
        """Resolve a durable runtime task created by a pending tool call."""

        call_id = str(snapshot.get("call_id", "") or "").strip()
        if not call_id:
            return None
        try:
            from ..runtime import RuntimeTaskManager

            record = RuntimeTaskManager.find_by_invocation(
                call_id,
                session_id=str(getattr(self.agent, "session_id", "") or ""),
            )
            if record is None:
                return None
            if str(record.get("worker_session_id", "") or "").strip():
                from ..team.coordinator import reconcile_orphaned_worker_runtime_task

                record = await reconcile_orphaned_worker_runtime_task(record)
            return record
        except Exception:
            return None

    async def _detached_tool_reference(
        self,
        tool_call: ToolCall,
    ) -> dict[str, Any]:
        """Resolve the durable job or child identity before closing a parent wait."""

        call_id = str(getattr(tool_call, "call_id", "") or "").strip()
        session_id = str(getattr(self.agent, "session_id", "") or "").strip()
        owner = getattr(self.agent, "_existing_session", None)
        owner_kwargs = {
            key: str(getattr(owner, key, "") or "").strip()
            for key in ("tenant_id", "user_id", "workspace_id")
            if str(getattr(owner, key, "") or "").strip()
        }
        for attempt in range(21):
            runtime_task = await self._runtime_task_for_tool_snapshot(
                self._tool_call_snapshot(tool_call)
            )
            if runtime_task:
                task_id = str(
                    runtime_task.get("task_id")
                    or runtime_task.get("runtime_id")
                    or ""
                ).strip()
                child_session_id = str(
                    runtime_task.get("worker_session_id")
                    or runtime_task.get("child_session_id")
                    or ""
                ).strip()
                return {
                    **({"runtime_task_id": task_id} if task_id else {}),
                    **(
                        {"child_session_id": child_session_id}
                        if child_session_id
                        else {}
                    ),
                }

            if call_id and session_id:
                try:
                    from ..session.manager import SessionManager

                    children = await SessionManager.list(
                        parent_id=session_id,
                        **owner_kwargs,
                    )
                    for child in children:
                        child_metadata = dict(
                            getattr(child, "metadata", {}) or {}
                        )
                        scope = child_metadata.get("delegation_scope")
                        if not isinstance(scope, dict):
                            continue
                        if str(scope.get("origin_tool_call_id") or "") != call_id:
                            continue
                        return {
                            "child_session_id": str(
                                getattr(child, "id", "") or ""
                            )
                        }
                except Exception:
                    pass

            for key in (
                "child_session_id",
                "runtime_task_id",
                "task_id",
                "job_id",
                "external_id",
            ):
                value = str(
                    (getattr(tool_call, "metadata", {}) or {}).get(key) or ""
                ).strip()
                if value:
                    return {
                        (
                            "child_session_id"
                            if key == "child_session_id"
                            else "runtime_task_id"
                        ): value
                    }
            if attempt < 20:
                await asyncio.sleep(0.05)
        return {"origin_tool_call_id": call_id} if call_id else {}

    def _append_recovered_runtime_tool_result(
        self,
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
                    f"Delegated runtime task {task_id or '(unknown)'} is waiting "
                    "for parent or user input."
                )
            else:
                summary = (
                    f"Recovered delegated runtime task {task_id or '(unknown)'} "
                    f"with status {status}."
                )

        tool_call.state = ToolState.ERROR if terminal_error else ToolState.COMPLETED
        tool_call.output = "" if terminal_error else summary
        tool_call.error = summary if terminal_error else None
        tool_call.end_time = self.agent._current_time()
        metadata = dict(getattr(tool_call, "metadata", {}) or {})
        metadata.update(
            {
                "runtime_recovered": True,
                "runtime_task_id": task_id,
                "runtime_task_status": status,
                "retryable": status in {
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
            id=self.agent._generate_id(),
            parent_id=parent_id,
        )
        tool_result_msg.tool_calls = [tool_call]
        self.agent.messages.append(tool_result_msg)
        self._append_session_event(
            "tool.result.recovered",
            payload={
                "parent_id": parent_id,
                "tool_result_message_id": tool_result_msg.id,
                "runtime_task_id": task_id,
                "runtime_task_status": status,
                "tool_call": self._tool_call_snapshot(tool_call),
            },
            metadata={"runtime_recovered": True},
        )
        return tool_result_msg

    async def _recover_incomplete_turn_if_needed(self) -> None:
        session = await self._turn_session()
        if session is None:
            return
        active_turn = dict(
            (getattr(session, "metadata", {}) or {}).get(TURN_STATE_METADATA_KEY) or {}
        )
        if not active_turn:
            return

        state = str(active_turn.get("state", "") or "").strip().lower()
        if state in TERMINAL_TURN_STATES:
            await self._persist_turn_state(
                turn_id=str(active_turn.get("turn_id", "") or ""),
                state=state,
                clear_active=True,
            )
            return

        reason = (
            "Previous turn was interrupted before this tool call produced a "
            "recorded result."
        )
        if (
            state in {"assistant_ready", "executing_tool", "tool_result_recorded"}
            or state.startswith("waiting_")
        ):
            parent_id = str(active_turn.get("assistant_message_id", "") or "")
            for snapshot in self._missing_tool_call_snapshots(active_turn):
                call_id = str(snapshot.get("call_id", "") or "").strip()
                tool_call = self._find_tool_call_in_history(call_id)
                if tool_call is None:
                    tool_call = self._tool_call_from_snapshot(snapshot)
                runtime_task = await self._runtime_task_for_tool_snapshot(snapshot)
                if runtime_task is not None:
                    self._append_recovered_runtime_tool_result(
                        tool_call,
                        parent_id=parent_id,
                        runtime_task=runtime_task,
                    )
                else:
                    self._append_interrupted_tool_result(
                        tool_call,
                        parent_id=parent_id,
                        reason=reason,
                    )

        await self._persist_turn_state(
            turn_id=str(active_turn.get("turn_id", "") or ""),
            state="interrupted",
            user_message_id=str(active_turn.get("user_message_id", "") or ""),
            assistant_message_id=str(active_turn.get("assistant_message_id", "") or ""),
            iteration=active_turn.get("iteration"),
            error=f"Recovered incomplete turn from state: {state or 'unknown'}",
            clear_active=True,
        )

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
        paths: list[str] = []
        seen: set[str] = set()
        for msg in self.agent.messages[turn_start_index:]:
            if str(getattr(msg, "role", "") or "") != "tool":
                continue
            for tool_call in getattr(msg, "tool_calls", []) or []:
                metadata = dict(getattr(tool_call, "metadata", {}) or {})
                raw_paths = metadata.get("downloaded_pdf_paths")
                if isinstance(raw_paths, str):
                    candidates = [raw_paths]
                elif isinstance(raw_paths, list):
                    candidates = raw_paths
                else:
                    candidates = []
                for item in candidates:
                    normalized = str(item or "").strip()
                    if not normalized or normalized in seen:
                        continue
                    seen.add(normalized)
                    paths.append(normalized)
        return paths

    @staticmethod
    def _contract_requires_json(contract: Any = None) -> bool:
        for deliverable in getattr(contract, "deliverables", []) or []:
            if bool(getattr(deliverable, "required", True)) and str(
                getattr(deliverable, "kind", "") or ""
            ).strip().lower() == "json":
                return True
        return False

    def _append_downloaded_pdf_paths(
        self,
        content: str,
        *,
        turn_start_index: int,
        contract: Any = None,
    ) -> str:
        if (
            isinstance(self.agent._output_format, dict)
            and self.agent._output_format.get("type") == "json_schema"
        ):
            return content
        if self._contract_requires_json(contract):
            return str(content or "").strip()

        downloaded_paths = self._collect_downloaded_pdf_paths(
            turn_start_index=turn_start_index,
        )
        if not downloaded_paths:
            return content

        base = str(content or "").strip()
        missing_paths = [path for path in downloaded_paths if path not in base]
        if not missing_paths:
            return base

        path_lines: list[str] = []
        if len(missing_paths) == 1:
            path_lines.append(f"下载完成的 PDF 绝对路径: {missing_paths[0]}")
        else:
            path_lines.append("下载完成的 PDF 绝对路径:")
            for path in missing_paths[:10]:
                path_lines.append(f"- {path}")
            if len(missing_paths) > 10:
                path_lines.append(
                    f"- 其余 {len(missing_paths) - 10} 个路径见 candidate_papers.json"
                )

        if not base:
            return "\n".join(path_lines)
        return f"{base}\n\n" + "\n".join(path_lines)

    async def _maybe_intercept_duplicate_tool_retry(
        self,
        *,
        user_message: str,
        tool_call: ToolCall,
        turn_start_index: int,
    ) -> Optional[ToolResult]:
        if tool_call.tool_name == "task":
            return None  # Task retries use the per-task limit below.
        previous_failures = self._matching_failed_tool_calls(
            tool_call,
            turn_start_index=turn_start_index,
        )
        if not previous_failures:
            return None

        latest_failure = previous_failures[-1]
        latest_metadata = dict(getattr(latest_failure, "metadata", {}) or {})
        recovery = dict(latest_metadata.get("recovery") or {})
        if (
            is_computer_tool(tool_call.tool_name)
            and recovery.get("action") == "observe_then_replan"
            and self._computer_observed_after_failure(
                latest_failure,
                turn_start_index=turn_start_index,
            )
        ):
            return None
        review = latest_metadata.get("retry_review")
        decision = (
            str(review.get("decision", "") or "").strip().lower()
            if isinstance(review, dict)
            else ""
        )
        if not decision:
            from ..review.loop import run_tool_retry_review
            from ..server.auth import session_result_verification_settings

            retry_settings = await session_result_verification_settings(await self._turn_session())

            review = await run_tool_retry_review(
                use_model=retry_settings["enabled"],
                verification_mode=retry_settings["mode"],
                workdir=self.agent.workdir or "",
                parent_session_id=self.agent.session_id,
                user_message=user_message,
                tool_name=tool_call.tool_name,
                tool_arguments=dict(tool_call.arguments or {}),
                attempt_count=len(previous_failures) + 1,
                previous_error=str(getattr(latest_failure, "error", "") or ""),
                previous_output=str(getattr(latest_failure, "output", "") or ""),
                previous_metadata=latest_metadata,
                tool_trace=self._tool_trace_for_review(
                    turn_start_index=turn_start_index,
                ),
            )
        blocked = loop_guard.duplicate_retry_result(
            tool_call,
            previous_attempt_count=len(previous_failures),
            latest_failure=latest_failure,
            latest_metadata=latest_metadata,
            review=review,
        )
        if blocked is None:
            return None
        return self._apply_synthetic_tool_result(tool_call, blocked)

    def _goal_has_chat_deliverable(self, contract: OutcomeContract) -> bool:
        from ..tools.builtin.goal_checkpoint import goal_checkpoint_active
        if goal_checkpoint_active.get() and getattr(self.agent, "_goal_text_repair", False) is True:
            # The supervisor has already classified the original deliverable.
            # Quoting a file name in its draft must not turn a chat revision into file work.
            return True
        return (
            goal_checkpoint_active.get()
            and not _workflow_stage_uses_its_own_validation(self.agent)
            and all(not item.required or item.kind in {"message", "json"} for item in contract.deliverables)
            and not any(item.required and item.expected_artifacts for item in contract.success_criteria)
        )

    def _goal_has_verified_files(self, contract: OutcomeContract, validation: OutcomeValidationResult) -> bool:
        """An actual file delivery may request final goal review without a checkpoint."""
        from ..tools.builtin.goal_checkpoint import goal_checkpoint_active

        if (not goal_checkpoint_active.get() or _workflow_stage_uses_its_own_validation(self.agent)
                or validation.verdict != "pass" or validation.verification_status != "VERIFIED"
                or validation.needs_user_confirmation or validation.failed_criteria
                or validation.missing_deliverables or validation.unsupported_claims):
            return False
        planning = (contract.metadata or {}).get("planning") or {}
        if (not isinstance(planning, dict) or planning.get("source") != "automatic"
                or planning.get("reason_code") != "explicit_file_mutation_target"):
            return False
        required = {c.criterion_id for c in contract.success_criteria
                    if c.required and c.expected_artifacts and "artifact_changed" in c.verifier_refs}
        passed = {item.get("criterion_id") for item in validation.criterion_results if item.get("status") == "pass"}
        return bool(required) and required <= passed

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
            final_message.content, turn_messages, require_read=True,
        )
        if citation_repairs:
            final_message.metadata['citation_format_repairs'] = citation_repairs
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
        grounding = dict(
            getattr(self.agent, "_last_research_grounding", {}) or {}
        )
        grounding_sources = list(grounding.get("sources") or [])
        for message in turn_messages:
            for tool_call in list(getattr(message, "tool_calls", []) or []):
                metadata = dict(getattr(tool_call, "metadata", {}) or {})
                tool_grounding = metadata.get("research_grounding")
                if isinstance(tool_grounding, dict):
                    grounding_sources.extend(list(tool_grounding.get("sources") or []))
        if grounding or grounding_sources:
            deduped_sources: list[dict[str, Any]] = []
            seen_sources: set[tuple[str, str, str]] = set()
            for source in grounding_sources:
                if not isinstance(source, dict):
                    continue
                marker = (
                    str(source.get("asset_id") or ""),
                    str(source.get("object_id") or ""),
                    str(source.get("chunk_id") or ""),
                )
                if marker in seen_sources:
                    continue
                seen_sources.add(marker)
                deduped_sources.append(dict(source))
            grounding["schema"] = "tcode.research-grounding.v1"
            grounding["sources"] = deduped_sources[:24]
            final_message.research_grounding = grounding
        self._attach_presented_content_blocks(final_message, turn_messages)

        from ..runtime.evidence_ledger import EvidenceLedger
        from ..runtime.proof_pack import proof_pack_enabled

        active_contract = getattr(self.agent, "_active_outcome_contract", None)
        if (
            proof_pack_enabled()
            and active_contract is not None
            and not dict(getattr(self.agent, "_last_proof_pack", {}) or {})
        ):
            validation_payload = dict(
                getattr(self.agent, "_last_outcome_validation", {}) or {}
            )
            validation_payload.setdefault(
                "verdict",
                {
                    "completed": "pass",
                    "partial": "partial",
                    "blocked": "blocked",
                    "failed": "partial",
                    "cancelled": "blocked",
                }.get(normalized_completion, "partial"),
            )
            validation_payload.setdefault("validator", "terminal_fallback")
            proof_payload = self._store_proof_pack(
                content=str(getattr(final_message, "content", "") or ""),
                contract=active_contract,
                validation=validation_payload,
                ledger=EvidenceLedger.from_messages(turn_messages),
            )
            validation_payload["proof_pack"] = proof_payload
            self.agent._last_outcome_validation = validation_payload

        from ..guard import public_outcome_projection

        validation_payload = dict(
            getattr(self.agent, "_last_outcome_validation", {}) or {}
        )
        if not validation_payload:
            plan = getattr(self.agent, "_active_outcome_plan", None)
            validation_payload = {
                "validator": "terminal_fallback",
                "verdict": (
                    "pass" if normalized_completion == "completed" else normalized_completion
                ),
                "verification_status": (
                    "NOT_REQUIRED"
                    if plan is not None
                    and not bool(getattr(plan, "formal_verification", False))
                    else (
                        "PARTIAL"
                        if normalized_completion in {"partial", "failed"}
                        else "UNVERIFIED"
                    )
                ),
                "confidence": 0.5 if normalized_completion == "completed" else 0.0,
            }
            self.agent._last_outcome_validation = validation_payload
        public_verification = public_outcome_projection(validation_payload)
        if active_contract is not None:
            public_verification.update(
                {
                    "contract_id": str(
                        getattr(active_contract, "contract_id", "") or ""
                    ),
                    "contract_version": int(
                        getattr(active_contract, "version", 0) or 0
                    ),
                }
            )
            superseded_by = dict(
                getattr(self.agent, "_superseded_outcome_contracts", {}) or {}
            ).get(
                (
                    public_verification["contract_id"],
                    public_verification["contract_version"],
                )
            )
            if isinstance(superseded_by, dict):
                superseding_contract = dict(superseded_by)
                public_verification.update(
                    {
                        "verification_status": "UNVERIFIED",
                        "confidence": 0.0,
                        "superseded": True,
                        "superseded_by_contract_version": int(
                            superseding_contract.get("contract_version", 0) or 0
                        ),
                    }
                )
                if superseding_contract.get("contract_id"):
                    public_verification["superseded_by_contract_id"] = str(
                        superseding_contract["contract_id"]
                    )
                if superseding_contract.get("goal_id"):
                    public_verification["superseded_by_goal_id"] = str(
                        superseding_contract["goal_id"]
                    )
        final_message.verification = public_verification

        # Hook: agent.response
        response_content = str(getattr(final_message, "content", "") or "")[:500]
        self.agent._emit_agent_hook("agent.response", {
            "agent": self.agent.agent_info.name,
            "session_id": self.agent.session_id,
            "response_preview": response_content,
            "turn_count": len(turn_messages),
        })

        reflection = None
        try:
            reflection = await _turn_io(
                LearningManager.capture_turn, agent=self.agent,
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
                extra={
                    "outcome_status": str(
                        getattr(self.agent, "_last_outcome_status", "") or ""
                    ),
                    "outcome_validation": dict(
                        getattr(self.agent, "_last_outcome_validation", {}) or {}
                    ),
                    "outcome_contract": dict(
                        getattr(self.agent, "_last_outcome_contract", {}) or {}
                    ),
                    "outcome_plan": dict(
                        getattr(self.agent, "_last_outcome_plan", {}) or {}
                    ),
                    "proof_pack": dict(
                        getattr(self.agent, "_last_proof_pack", {}) or {}
                    ),
                    "research_route": dict(
                        getattr(self.agent, "_last_research_turn_route", {}) or {}
                    ),
                    "research_grounding": dict(
                        getattr(final_message, "research_grounding", {}) or {}
                    ),
                    "research_route_model_fallback_calls": int(
                        getattr(
                            self.agent,
                            "_research_route_model_fallback_calls",
                            {},
                        ).get(turn_id, 0)
                    ),
                },
                clear_active=True,
            )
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
        async for message in driver.stream(
            user_message,
            output_format,
            outcome_contract,
        ):
            yield message

    async def _drive_turn_with_lease(self, *args, **kwargs) -> AsyncIterator[Message]:
        """Keep an owned turn alive across preparation and provider/tool waits."""
        from contextlib import aclosing
        await self._emit_llm_progress("preparing", iteration=0)
        port = getattr(self.agent, "_guidance_port", None)
        owner_id = str(getattr(self.agent, "_guidance_owner_id", "") or "")
        async def renew():
            while True:
                await asyncio.sleep(5)
                turn_id = str(getattr(self, "_active_guidance_turn_id", "") or "")
                if not turn_id:
                    continue
                try:
                    await port.heartbeat_turn_owner(
                        session_id=str(getattr(self.agent, "session_id", "") or ""),
                        turn_id=turn_id, owner_id=owner_id,
                        phase=str(getattr(self, "_guidance_lease_phase", "preparing")),
                        stream_epoch=int(getattr(self.agent, "_guidance_stream_epoch", 0) or 0),
                    )
                except Exception:
                    pass  # Ownership and completion checks still reject lost turns.
        heartbeat = asyncio.create_task(renew()) if port is not None and owner_id else None
        try:
            async with aclosing(self._drive_turn(*args, **kwargs)) as stream:
                async for message in stream:
                    yield message
        finally:
            self.agent._improvement = None
            gui = getattr(self, "_gui_plan", None)
            self._gui_plan = None
            if gui is not None:
                await gui.close()
            vision = getattr(self.agent, "_computer_turn_vision", None)
            self.agent._computer_turn_vision = None
            if vision is not None:
                await vision.close()
            browser = getattr(self, "_browser_loop", None)
            self._browser_loop = None
            self._browser_vision_cache = {}
            if browser is not None:
                await browser.close()
            loop = getattr(self, "_computer_loop", None)
            self._computer_loop = None
            if loop is not None:
                await loop.close()
            if heartbeat is not None:
                heartbeat.cancel()
                with suppress(asyncio.CancelledError):
                    await heartbeat
            # Preparation/stream closure can exit before terminal persistence.
            # Release only this turn's exact owner; never clear another run.
            turn_id = str(getattr(self, "_active_guidance_turn_id", "") or "")
            self._active_guidance_turn_id = ""
            if port is not None and owner_id and turn_id:
                try:
                    await port.clear_turn_owner(
                        session_id=str(getattr(self.agent, "session_id", "") or ""),
                        turn_id=turn_id, owner_id=owner_id,
                    )
                except Exception:
                    pass  # The existing lease expiry remains the fallback.

    async def _prepare_turn(
        self,
        user_message: str,
        output_format: Optional[dict[str, Any]],
        outcome_contract: Optional[dict[str, Any]],
    ) -> tuple[Message, int, OutcomeContract]:
        """Reset turn state, recover prior work and persist the new user message.

        Agent fields remain the public runtime projection used by tools and
        guidance. This phase owns their initial values for the new turn.
        """
        from ..task.outcome_planner import OutcomeContractPlanner
        from ..runtime.workspace_registry import bind_plugin_workspace
        # Lightweight adapters and tests may not own a workspace.  Binding an
        # empty scope is valid and keeps process-global registries isolated.
        bind_plugin_workspace(getattr(self.agent, "workdir", ""))

        self.agent._output_format = output_format
        next_user_metadata: dict[str, Any] = {}
        next_user_message_id = ""
        consume_user_context = getattr(
            self.agent, "consume_next_user_message_context", None
        )
        if callable(consume_user_context):
            next_user_metadata, next_user_message_id = consume_user_context()
        self.agent._active_async_completion_receipt = dict(
            next_user_metadata.get("async_completion_receipt") or {}
        )
        from ..server.auth import session_result_verification_settings
        session = await self._turn_session()
        verification_settings = await session_result_verification_settings(session)
        from ..tools.builtin.goal_checkpoint import goal_checkpoint_active

        planning_text = user_message
        goal = ((getattr(session, 'metadata', None) or {}).get('goal_mode') or {})
        if (goal_checkpoint_active.get() and next_user_metadata.get('goal_id')
                and next_user_metadata['goal_id'] == goal.get('id') and goal.get('objective')):
            # Supervisor prompts contain instructions about artifacts and evidence,
            # but the user may have requested only a read or a chat deliverable.
            planning_text = '\n'.join(str(item) for item in
                [goal['objective'], goal.get('criteria'), *(goal.get('guidance') or [])] if item)
        outcome_plan = await OutcomeContractPlanner.plan_turn(
            planning_text,
            output_format=output_format,
            supplied=outcome_contract,
            workspace_root=str(getattr(self.agent, "workdir", "") or ""),
            provider=self.agent.provider if verification_settings["mode"] != "light" else None,
            verification_enabled=verification_settings["enabled"],
            usage_session=session,
        )
        contract = outcome_plan.contract
        contract.metadata["verification_mode"] = verification_settings["mode"]
        from ..guard.outcome_guard import verification_repair_limit
        contract.max_repair_attempts = min(contract.max_repair_attempts, verification_repair_limit(verification_settings["mode"]))
        self.agent._active_outcome_contract = contract
        self.agent._active_outcome_plan = outcome_plan
        self.agent._last_outcome_status = ""
        self.agent._last_outcome_validation = {}
        self.agent._last_outcome_contract = contract.to_dict()
        self.agent._last_outcome_plan = outcome_plan.to_dict()
        self.agent._last_proof_pack = {}
        if self.agent._abort_event.is_set():
            self.agent._abort_event.clear()
        await self._recover_incomplete_turn_if_needed()
        session = await self._turn_session()
        # An empty history is hydrated again by _turn_session. A named
        # site's admitted user row is this very turn, never prior history.
        if next_user_message_id and (getattr(session, "metadata", None) or {}).get("private_site"):
            self.agent.messages = [m for m in self.agent.messages if m.id != next_user_message_id]
        turn_start_index = len(self.agent.messages)
        from .subtask_resume import load_subtask_continuation
        continuation = await load_subtask_continuation(
            session, self.agent.messages, user_message,
        )
        self.agent._subtask_continuation = continuation
        if continuation:
            next_user_metadata["subtask_resume_origin"] = continuation["origin"]

        user_msg = Message(
            role="user",
            content=user_message,
            id=next_user_message_id or self.agent._generate_id(),
            input_images=(
                self.agent.consume_next_user_input_images()
                if callable(getattr(self.agent, "consume_next_user_input_images", None))
                else []
            ),
            metadata=next_user_metadata,
            presentation="async_hidden_prompt" if getattr(self.agent, "_goal_text_repair", False) is True else None,
        )
        turn_id = f"turn-{user_msg.id}"
        computer_task_text = getattr(self.agent, "_next_computer_task_text", "")
        self.agent._next_computer_task_text = ""
        self.agent._computer_task_intent = (
            {"task_id": self.agent.session_id, "turn_id": turn_id,
             "user_message_id": user_msg.id, "text": user_message}
            if computer_task_text and computer_task_text == user_message else None
        )
        if self.agent._computer_task_intent:
            from ..tools.builtin.computer_vision import TurnVision
            self.agent._computer_turn_vision = TurnVision()
        self._active_guidance_turn_id = turn_id
        self.agent._research_route_prompt_expected_turn_id = ""
        self.agent._pending_research_route_envelope = {}
        self.agent._research_route_committed_turn_id = ""
        self.agent._last_research_turn_route = {}
        self.agent._last_research_grounding = {}
        self.agent._research_route_model_fallback_calls = {turn_id: 0}
        self.agent.messages.append(user_msg)
        from ..learning.runtime import bind_turn
        bind_turn(self.agent, session, user_msg, in_goal=goal_checkpoint_active.get(),
                  supplied_contract=outcome_contract)
        guidance_port = getattr(self.agent, "_guidance_port", None)
        guidance_owner_id = str(
            getattr(self.agent, "_guidance_owner_id", "") or ""
        )
        if guidance_port is not None and guidance_owner_id:
            await guidance_port.register_turn_owner(
                session_id=str(getattr(self.agent, "session_id", "") or ""),
                turn_id=turn_id,
                owner_id=guidance_owner_id,
                phase="preparing",
            )
        from ..guard import deterministic_verifier_enabled, outcome_guard_enabled
        from ..runtime.proof_pack import proof_pack_enabled

        if (
            outcome_guard_enabled()
            or deterministic_verifier_enabled()
            or proof_pack_enabled()
        ):
            await _turn_io(
                self._append_session_event, "outcome.contract.created",
                payload={
                    "turn_id": turn_id,
                    "contract": contract.to_v2_dict(),
                    "plan": outcome_plan.to_dict(),
                },
                metadata={
                    "contract_id": contract.contract_id,
                    "goal_id": contract.goal_id,
                    "proof_level": contract.proof_level,
                    "required_proof_level": contract.required_proof_level,
                },
            )
        await self._persist_turn_state(
            turn_id=turn_id,
            state="preparing",
            user_message_id=user_msg.id,
            extra={
                "outcome_contract": contract.to_dict(),
                "outcome_plan": outcome_plan.to_dict(),
            },
        )
        return user_msg, turn_start_index, contract

    async def _compact_turn_context(
        self, *, turn_id: str, user_message_id: str, iteration: int,
    ) -> None:
        """Compact context and persist the terminal checkpoint if it fails."""
        await self._persist_turn_state(
            turn_id=turn_id,
            state="compacting",
            user_message_id=user_message_id,
            iteration=iteration,
            extra=self._compaction_state_extra(),
        )
        try:
            await self.agent._check_auto_compact()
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
        turn_start_index: int | None = None,
    ) -> Message:
        """Project model output, advance usage counters and persist the message."""
        from ..tools.builtin.goal_checkpoint import goal_checkpoint_active

        goal_metadata = {}
        if goal_chat or goal_checkpoint_active.get():
            from ..runtime.goal_evidence import is_observed_record, split_goal_evidence

            ids = set()
            if turn_start_index is not None and '"call_id"' in (response_content or ""):
                ids = {c.call_id for m in self.agent.messages[turn_start_index:] if m.role == "tool"
                       for c in m.tool_calls or [] if c.call_id and is_observed_record(c)}
            response_content, bindings, malformed = split_goal_evidence(response_content or "", observed_ids=ids)
            if bindings or malformed:
                goal_metadata = {"goal_evidence": bindings, "goal_evidence_malformed": malformed}
        has_prose = bool(str(response_content or '').strip())
        parsed_tool_calls = []
        if tool_calls:
            parsed_tool_calls = [
                self.agent._parse_tool_call(tc) for tc in tool_calls
            ]
            if not has_prose:
                from ..message_context import pending_guidance_handoff

                # A tool-only request belongs in the tool log, not the conversation.
                # A user steering handoff still needs its actual interruption status.
                response_content = ""
                handoffs = pending_guidance_handoff(self.agent.messages)
                if handoffs:
                    handoff = handoffs[-1].metadata["guidance_handoff"]
                    outcome = handoff["previous_tool"].get("outcome")
                    previous = {
                        "stop_confirmed": "刚才的步骤已停止；已经发生的变更不会自动撤回。",
                        "stop_unconfirmed": "我尝试停止了刚才的步骤，但还没确认它是否完全停下。",
                        "background_continues": "我不再等待刚才的步骤，但它仍可能在后台运行。",
                        "returned": "刚才的步骤已经返回，我会按你的新要求判断它的结果还能不能用。",
                    }.get(outcome, "")
                    skipped = "旧计划里尚未开始的步骤先不跑。" if handoff["skipped_tool_count"] else ""
                    response_content = f"收到你的修改。{previous}{skipped}"
        is_commentary = bool(parsed_tool_calls and response_content)
        if is_commentary or (streamed and not parsed_tool_calls):
            await self._emit_model_output_event(
                status="completed",
                iteration=iteration,
                message_id=stream_message_id,
                content=response_content,
                presentation="commentary" if is_commentary else "final",
            )

        # 统一入口允许最小合同测试桩省略 Usage；真实 Agent 仍使用累计值。
        total_usage = getattr(self.agent, "total_usage", None) or Usage()
        turn_usage = Usage(
            prompt_tokens=total_usage.prompt_tokens
            - getattr(self.agent, "_prev_prompt_tokens", 0),
            completion_tokens=total_usage.completion_tokens
            - getattr(self.agent, "_prev_completion_tokens", 0),
            total_tokens=total_usage.total_tokens
            - getattr(self.agent, "_prev_total_tokens", 0),
        )

        assistant_msg = Message(
            role="assistant",
            content=response_content,
            tool_calls=parsed_tool_calls,
            id=stream_message_id,
            parent_id=user_message_id,
            usage=turn_usage if turn_usage.total_tokens > 0 else None,
            presentation="commentary" if is_commentary else None,
            metadata={
                **goal_metadata,
                **({"host_tool_dispatch": True} if host_tool_dispatch and parsed_tool_calls else {}),
                "stream_epoch": int(
                    getattr(self.agent, "_guidance_stream_epoch", 0) or 0
                ),
                **({"reasoning_content": model_response.reasoning_content}
                   if getattr(model_response, "reasoning_content", None) is not None else {}),
                **({"reasoning_blocks": model_response.reasoning_blocks}
                   if getattr(model_response, "reasoning_blocks", None) else {}),
            },
        )

        self.agent._prev_prompt_tokens = total_usage.prompt_tokens
        self.agent._prev_completion_tokens = (
            total_usage.completion_tokens
        )
        self.agent._prev_total_tokens = total_usage.total_tokens

        self.agent.messages.append(assistant_msg)
        if goal_chat and has_prose and parsed_tool_calls and all(
            call.tool_name == 'goal_checkpoint' for call in parsed_tool_calls
        ):
            assistant_msg._goal_checkpoint_prose = True
        await self._persist_turn_state(
            turn_id=turn_id,
            state="assistant_ready" if tool_calls else "finalizing",
            user_message_id=user_message_id,
            assistant_message_id=assistant_msg.id,
            iteration=iteration,
            pending_tool_calls=assistant_msg.tool_calls if tool_calls else None,
        )
        return assistant_msg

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
        """Record missing-evidence warnings without delaying final delivery."""
        from ..guard import (
            check_thin_trace, check_hallucinated_tool_refs,
            check_incomplete_paper_json, guard_enabled,
        )
        from ..tools.capabilities import _CAPABILITY_MAP

        if not guard_enabled():
            return None
        turn_msgs = self.agent.messages[turn_start_index:]
        should_block, hint = check_thin_trace(turn_msgs, _CAPABILITY_MAP, contract=contract)
        if not should_block:
            if hint:
                assistant_msg.metadata = {**(assistant_msg.metadata or {}), "unverified_delivery": hint}
            should_block, hint = check_incomplete_paper_json(
                assistant_msg.content, turn_msgs,
            )
        if should_block:
            # Missing result evidence is advisory; execution permissions and input
            # validation remain enforced at their own boundaries.
            assistant_msg.metadata = {**(assistant_msg.metadata or {}), "validation_warnings": [hint]}
            self._append_session_event("turn.final_answer_warning", payload={"warning": hint})
            return None
        warning = check_hallucinated_tool_refs(
            final_content=assistant_msg.content, turn_messages=turn_msgs,
            all_tool_ids=set(_CAPABILITY_MAP.keys()),
        )
        if warning:
            # Keep verification notes out of user content, including plain JSON
            # requests without a formal response schema and future turn context.
            assistant_msg.metadata = {**(assistant_msg.metadata or {}), "unverified_tool_use": warning}
            self._append_session_event("turn.hallucinated_tool_warning", payload={"warning": warning})
        return None

    def _merge_delivery_findings(self, assistant_msg, validation):
        metadata = assistant_msg.metadata or {}
        warning = metadata.get("unverified_tool_use")
        if warning and validation.validator != "disabled" and warning not in validation.warnings:
            validation.warnings.append(warning)
            self.agent._last_outcome_validation.update(validation.to_dict())
        if not getattr(validation, "advisory", False):
            return
        failures = metadata.get("validation_warnings", [])
        if failures:
            validation.failed_criteria.extend(failures)
            validation.verification_status = "PARTIAL"
            validation.confidence = min(validation.confidence, 0.69)
        elif metadata.get("unverified_delivery") and validation.verification_status == "NOT_REQUIRED" and validation.validator != "disabled":
            # Only annotate an observational result. Never override independent validation.
            validation.warnings.append(metadata["unverified_delivery"])
            validation.verification_status = "UNVERIFIED"
        else:
            return
        self.agent._last_outcome_validation.update(validation.to_dict())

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

        from contextlib import aclosing

        from ..runtime.guidance import GuidanceSafePoint
        from .turn import batch, delivery, model, preparation, response
        from .turn.state import Iteration, ToolBatch, TurnState

        user_msg, turn_start_index, contract = await self._prepare_turn(
            user_message, output_format, outcome_contract,
        )
        turn = TurnState(
            engine=self,
            user_message=user_message,
            user=user_msg,
            start=turn_start_index,
            contract=contract,
            turn_id=f"turn-{user_msg.id}",
            goal_preparation=bool(getattr(self.agent, "_goal_queue_preparation", False)),
            text_repair=getattr(self.agent, "_goal_text_repair", False) is True,
        )
        selected_skill_loader = getattr(self.agent, "_preload_selected_skills", None)
        if not (turn.goal_preparation or turn.text_repair):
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

        ready_to_finalize = False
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

            guidance = await turn.pending(GuidanceSafePoint.BEFORE_MODEL_CALL)
            if guidance:
                for message in guidance:
                    yield message
                continue

            previous_handler = await model.prepare(turn, step)
            try:
                reply, guidance = await model.decide(turn, step, previous_handler)
                if reply is None:
                    for message in guidance:
                        yield message
                    continue
            except (asyncio.CancelledError, KeyboardInterrupt):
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
                fallback = await model.recover(turn, step, exc)
                if fallback is None:
                    raise
                yield fallback
                return

            print(
                f"[Agent] {'Browser step ready' if step.browser_step else 'LLM response received'}: session={self.agent.session_id}, "
                f"iteration={turn.iteration}"
            )

            if response.interrupted(turn, reply):
                yield await response.deliver_draft(turn, step, reply)
                return
            assistant = await response.publish(turn, step, reply)
            if assistant is None:
                continue
            yield assistant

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
            delivery.mark_goal_candidate(turn, reply, assistant, candidate)
            ready_to_finalize = True
            break

        if (not ready_to_finalize and turn.iteration >= turn.max_iterations
                and self._can_deliver_interrupted_turn(turn.contract)):
            yield await turn.interrupt("turn_budget", "整理剩余结果")
            return
        await delivery.finish(turn)
