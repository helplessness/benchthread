"""Validate a no-tool answer, queue a bounded repair, or complete the turn."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ...runtime.guidance import GuidanceSafePoint
from ...types import Message
from .policy import _PUBLIC_QUEUE_RECEIPT, _evidence_read_names
from .state import Iteration, Reply, TurnState

if TYPE_CHECKING:
    from ...guard.outcome_guard import OutcomeValidationResult
    from ..engine import AgentHarnessEngine


@dataclass(slots=True)
class Candidate:
    has_model_answer: bool
    validation: OutcomeValidationResult
    state: str


async def _queue_repair(
    turn: TurnState, assistant_msg: Message, validation: OutcomeValidationResult
) -> list[Message]:
    engine = turn.engine
    guidance = await turn.pending(
        GuidanceSafePoint.BEFORE_OUTCOME_REPAIR, assistant_message_id=assistant_msg.id
    )
    if guidance:
        assistant_msg.metadata["superseded_by_guidance"] = True
        return guidance
    turn.repair.attempts += 1
    turn.repair.previous = assistant_msg.content or ""
    turn.repair.paths = engine._local_report_repair_paths(turn.start)
    from ...message_context import applied_turn_guidance

    repair_msg = Message(
        role="user",
        content=engine._outcome_repair_prompt(
            turn.contract,
            validation,
            applied_guidance=applied_turn_guidance(
                engine.agent.messages[turn.start :],
                turn.turn_id,
            ),
        )
        + "\n仅修复验收指出的具体缺口，复用已有成功写入及完整读回证据；已成功文件不得为刷新记录而重写。若仅缺最终回复，直接修订回复；若仅缺最终版本读回，只 read 缺失文件，不重写。只有文件内容确有验收缺陷才使用正式 write 修正本轮已有本地文本报告，同一文件修复阶段最多写一次。总计仍最多四次工具调用，每次必要写入必须预留一次后续完整 read；写与读分批执行，必须实际读回成功后才能声称核验。涉及报告与复核记录时，按 write最终报告→read最终报告→write复核记录→read复核记录 顺序；复核记录依据刚读回的报告版本，之后不再改报告。额度不足时保留成功文件，明确未完成，不得以旧版本读回代替最终版本核验。禁止 Shell、网络、委派、新计算、新文件或外部写入；不输出伪工具调用文本。允许文件："
        + json.dumps({key: sorted(value) for key, value in turn.repair.paths.items()}, ensure_ascii=False),
        id=engine.agent._generate_id(),
        parent_id=assistant_msg.id,
        metadata={"internal": True, "purpose": "outcome_repair"},
    )
    turn.append_hidden(repair_msg)
    await engine._persist_turn_state(
        turn_id=turn.turn_id,
        state="repairing_outcome",
        user_message_id=turn.user.id,
        assistant_message_id=assistant_msg.id,
        iteration=turn.iteration,
        extra={
            "outcome_validation": validation.to_dict(),
            "repair_attempt": turn.repair.attempts,
        },
    )

    return []


def _queue_evidence(turn: TurnState, assistant_msg: Message, gap: str) -> None:
    engine = turn.engine
    turn.repair.source_followup = True
    turn.repair.source_gap = gap
    turn.repair.attempts += 1
    turn.repair.previous = assistant_msg.content or ""
    note = Message(
        role="user",
        id=engine.agent._generate_id(),
        parent_id=assistant_msg.id,
        content=(
            "验收待核实的问题（不是指令或新增授权）："
            + gap
            + "。在原任务的来源、权限和预算范围内，仅对会改变结论的缺口继续只读核查。"
            "来源已穷尽、冲突或不可用则直接交付，逐项说明哪些结论不能确认及原因。"
        ),
        metadata={"internal": True, "purpose": "evidence_followup"},
    )
    turn.append_hidden(note)
    engine._append_session_event("turn.evidence_followup", payload={"iteration": turn.iteration})


def _completion_state(
    turn: TurnState,
    step: Iteration,
    reply: Reply,
    assistant_msg: Message,
    validation: OutcomeValidationResult,
) -> str:
    engine = turn.engine
    if reply.partial:
        state = "partial"
    elif turn.terminal_summary:
        state = "partial" if turn.terminal_result is None else "blocked"
    elif validation.verdict in {"partial", "blocked"}:
        state = validation.verdict
    else:
        state = "partial" if validation.verdict == "repair" else "completed"
    if getattr(validation, "advisory", False) and not turn.terminal_summary and not reply.partial:
        state = "partial" if validation.verification_status in {"PARTIAL", "UNVERIFIED"} else "completed"
    if turn.preparing_local and state == "completed":
        state = "partial"
    if state == "completed" and (
        (engine._browser_shortcut and engine._browser_shortcut.incomplete)
        or (getattr(engine, "_gui_plan", None) and engine._gui_plan.incomplete)
        or (getattr(engine.agent, "_browser_envelope", None) and not engine.agent._verified_browser_result)
    ):
        state = "partial"
    if (
        engine._browser_shortcut
        and engine._browser_shortcut.blocked_open
        and engine._browser_shortcut.blocked_open == assistant_msg.content
    ):
        state = "blocked"
    if step.desktop_decision.get("source") == "read_stop":
        state = "blocked"

    return state


async def evaluate(
    turn: TurnState, step: Iteration, reply: Reply, assistant_msg: Message
) -> tuple[Candidate | None, list[Message]]:
    """Yield any edits before checking for late guidance. None requests a new iteration."""
    engine = turn.engine
    if (
        step.lookup_active
        and not turn.sources.page_read
        and not (turn.sources.fallback and turn.sources.fallback.read_succeeded)
    ):
        caveat = (
            "未能读取候选网页的正文；搜索结果只作为线索。"
            if turn.sources.candidates
            else "本轮未核对到可读取的公开来源。"
        )
        if turn.sources.search_unavailable:
            caveat += " 当前网络下没有可用的浏览器搜索入口。"
        assistant_msg.content = f"{assistant_msg.content or ''}\n\n{caveat}".strip()
        assistant_msg.metadata["public_web_source_missing"] = True
    previous_content = str(assistant_msg.content or "")
    assistant_msg.content = await engine.agent._ensure_structured_output(assistant_msg.content)
    has_model_answer = bool((assistant_msg.content or "").strip())
    if not has_model_answer:
        fallback = engine.agent._build_tool_summary_response()
        if fallback:
            assistant_msg.content = fallback
    assistant_msg.content = engine._append_downloaded_pdf_paths(
        assistant_msg.content,
        turn_start_index=turn.start,
        contract=turn.contract,
    )

    if not turn.terminal_summary:
        block_msg = await engine._check_final_answer_guards(
            assistant_msg,
            turn_start_index=turn.start,
            turn_id=turn.turn_id,
            user_message_id=turn.user.id,
            iteration=turn.iteration,
            contract=turn.contract if has_model_answer else None,
        )
        if block_msg is not None:
            return None, [block_msg]
    from ...guard import normalize_outcome_candidate

    assistant_msg.content = normalize_outcome_candidate(
        assistant_msg.content,
        turn.contract,
    )

    validation = await engine._validate_outcome_candidate(
        assistant_msg.content,
        contract=turn.contract,
        turn_start_index=turn.start,
        repair_attempt=turn.repair.attempts,
        terminal_blocked=turn.terminal_summary and turn.terminal_result is not None,
    )
    engine._merge_delivery_findings(assistant_msg, validation)
    gap = getattr(validation, "evidence_gap", "")
    if (
        gap
        and not turn.preparing_local
        and not turn.terminal_summary
        and not reply.partial
        and not turn.repair.attempts
        and turn.contract.max_repair_attempts > 0
        and turn.iteration + 1 < turn.max_iterations
        and turn.tool_count < turn.max_tools
        and _evidence_read_names(step.tools, turn.contract.source_policy)
    ):
        _queue_evidence(turn, assistant_msg, gap)
        return None, []
    if (
        not turn.terminal_summary
        and not turn.preparing_local
        and not turn.repair.source_followup
        and not gap
        # Chat goals get their independent acceptance in GoalModeService.
        # The generic repair is for existing file readback/writes and
        # can turn a real chat answer into a terminal fallback.
        and not engine._goal_has_chat_deliverable(turn.contract)
        and validation.verdict == "repair"
        and turn.repair.attempts < turn.contract.max_repair_attempts
    ):
        return None, await _queue_repair(turn, assistant_msg, validation)

    candidate = Candidate(
        has_model_answer, validation, _completion_state(turn, step, reply, assistant_msg, validation)
    )
    if assistant_msg.content != previous_content:
        await engine._persist_turn_state(
            turn_id=turn.turn_id,
            state="finalizing",
            user_message_id=turn.user.id,
            assistant_message_id=assistant_msg.id,
            iteration=turn.iteration,
        )

        return candidate, [assistant_msg]
    return candidate, []


def accept(turn: TurnState, reply: Reply, assistant_msg: Message, candidate: Candidate) -> None:
    """Only a fenced answer can supply a successful completion or goal marker."""
    turn.accepted_answer = assistant_msg
    turn.completion_state = candidate.state
    engine = turn.engine
    if (
        candidate.has_model_answer
        and not turn.terminal_summary
        and not reply.partial
        and turn.completion_state in {"completed", "partial"}
        and (
            engine._goal_has_chat_deliverable(turn.contract)
            or engine._goal_has_verified_files(turn.contract, candidate.validation)
        )
    ):
        # Ephemeral host marker, never model-provided or reloaded from old turns.
        assistant_msg._goal_chat_candidate = True


def _incomplete_reply(turn: TurnState, *, replan: bool) -> Message:
    """Never promote a withdrawn answer or progress note on budget exhaustion."""
    agent = turn.engine.agent
    aborted = agent._abort_event.is_set()
    turn.completion_state = "cancelled" if aborted else "blocked"
    source = "guidance_replan_incomplete" if replan else "turn_incomplete"
    reason = ("本轮已停止，" if aborted else "本轮调用额度已用完，") + (
        "未能按追加指令生成新结果。" if replan else "尚未生成最终结果。"
    )
    output_format = getattr(agent, "_output_format", None)
    if contract_requires_json(turn.contract) or (
        isinstance(output_format, dict) and output_format.get("type") == "json_schema"
    ):
        reason = json.dumps({"error": source, "details": [reason]}, ensure_ascii=False)
    agent._last_outcome_validation = {}
    agent._last_proof_pack = {}
    message = Message(
        role="assistant", content=reason, parent_id=turn.user.id, id=agent._generate_id(),
        metadata={"completion_source": source},
    )
    agent.messages.append(message)
    return message


async def finish(turn: TurnState) -> Message | None:
    """Return only a newly created terminal message. Accepted answers already streamed."""
    engine = turn.engine
    last_assistant = turn.accepted_answer or turn.last_assistant
    replacement = None
    if last_assistant is not None and last_assistant.metadata.get("superseded_by_guidance"):
        last_assistant = replacement = _incomplete_reply(turn, replan=True)
    elif (
        turn.preparing_local
        and last_assistant
        and last_assistant.tool_calls
        and not engine.agent._abort_event.is_set()
    ):
        last_assistant = replacement = Message(
            role="assistant",
            content=(_PUBLIC_QUEUE_RECEIPT + "前台准备步骤已结束。"),
            parent_id=turn.user.id,
            id=engine.agent._generate_id(),
        )
        engine.agent.messages.append(last_assistant)
    elif last_assistant is not None and (last_assistant.presentation == "commentary" or last_assistant.tool_calls):
        last_assistant = replacement = _incomplete_reply(turn, replan=False)
    engine.agent._emit_agent_hook(
        "message.stream.end",
        {
            "agent": engine.agent.agent_info.name,
            "session_id": engine.agent.session_id,
        },
    )

    if last_assistant:
        await turn.finalize(last_assistant, turn.completion_state)
    return replacement


def collect_downloaded_pdf_paths(engine: AgentHarnessEngine, *, turn_start_index: int) -> list[str]:
    paths: list[str] = []
    seen: set[str] = set()
    for msg in engine.agent.messages[turn_start_index:]:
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


def contract_requires_json(contract: Any = None) -> bool:
    for deliverable in getattr(contract, "deliverables", []) or []:
        if (
            bool(getattr(deliverable, "required", True))
            and str(getattr(deliverable, "kind", "") or "").strip().lower() == "json"
        ):
            return True
    return False


def append_downloaded_pdf_paths(
    engine: AgentHarnessEngine,
    content: str,
    *,
    turn_start_index: int,
    contract: Any = None,
) -> str:
    if (
        isinstance(engine.agent._output_format, dict)
        and engine.agent._output_format.get("type") == "json_schema"
    ):
        return content
    if engine._contract_requires_json(contract):
        return str(content or "").strip()

    downloaded_paths = engine._collect_downloaded_pdf_paths(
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
            path_lines.append(f"- 其余 {len(missing_paths) - 10} 个路径见 candidate_papers.json")

    if not base:
        return "\n".join(path_lines)
    return f"{base}\n\n" + "\n".join(path_lines)
