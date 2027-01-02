"""Answer from validated images directly, or from one authorized reader receipt."""

from __future__ import annotations

from ...message_context import applied_turn_guidance, is_real_user_message
from ...runtime.async_resume import active_resume
from ...tools.builtin.goal_checkpoint import goal_checkpoint_active
from ..model.images import validated_upload_paths
from .state import Iteration, TurnState


def prepare(turn: TurnState, step: Iteration) -> None:
    user = turn.user
    if not user.input_images or (user.metadata or {}).get("image_question") is not True:
        return
    engine = turn.engine
    agent = engine.agent
    session = getattr(agent, "_existing_session", None)
    metadata = getattr(session, "metadata", None) or {}
    if (turn.iteration > 2 or turn.goal_id or turn.goal_preparation or turn.text_repair
            or turn.terminal_summary or turn.repair.attempts or turn.preparing_local
            or step.browser_route or step.team_request or step.followup_action or step.recovering
            or step.lookup_active or step.desktop_fast or turn.sources.lookup or turn.sources.followup
            or turn.sources.queued_read or turn.sources.desktop_read or turn.recovery.names
            or turn.repair.source_followup or turn.progress.synthesis
            or active_resume.get() or goal_checkpoint_active.get() or metadata.get("side_question")
            or metadata.get("scheduled_task_session") or getattr(agent, "_active_structure_context", None)
            or any(record.get("pending") for record in (metadata.get("side_chat_imports") or {}).values())
            or getattr(agent.agent_info, "name", "") != "build" or not agent.agent_info.native
            or getattr(session, "parent_id", None) or getattr(agent, "_subtask_continuation", None)
            or getattr(agent, "_plan_mode", False) or getattr(agent, "_output_format", None)
            or getattr(agent, "_active_async_completion_receipt", None)
            or getattr(engine, "_browser_shortcut", None) or getattr(engine, "_gui_plan", None)
            or getattr(agent, "_selected_workflow_key", lambda: "")()
            or any((getattr(agent, "_active_tool_trace_context", {}) or {}).get(key)
                   for key in ("workflow_run_id", "subagent_session_id", "parent_session_id"))
            or not is_real_user_message(user) or applied_turn_guidance(agent.messages[turn.start:], turn.turn_id)):
        return

    if turn.iteration == 2:
        # If the call was superseded, skipped or lost, allow the usual replan.
        # A denial or unavailable reader is still a receipt: explain, never retry.
        if turn.image_call_id and any(
            msg.role == "tool" and not (msg.metadata or {}).get("skipped")
            and any(c.call_id == turn.image_call_id and c.tool_name == "look_at" for c in msg.tool_calls)
            for msg in agent.messages[turn.start + 1:]
        ):
            step.tools = []
            step.image_answer = True
        return

    if turn.tool_count:
        return
    paths = validated_upload_paths(agent._prompt_builder, user)
    if not paths or len(paths) != len(user.input_images) or not all(
        item.get("sha256") and item.get("source") == "user_upload" for item in user.input_images
    ):
        return
    if agent._prompt_builder._configured_image_input_support() is True:
        # This model already receives the photos as structured input. Do not
        # offer a second way to read them or suggest a delegated inspection.
        step.tools = []
        step.image_answer = True
        return
    if (turn.max_iterations < 2 or turn.max_tools < 1
            or "look_at" in (metadata.get("request_denied_tools") or [])
            or not any(t.name == "look_at" and t.provider_id == "tcode.builtin" for t in step.tools)
            or agent._resolve_permission_action("look_at") == "deny"
            or not agent._needs_image_reader()):
        return
    question = user.content.partition("\n\n### File: ")[0].strip()
    step.image_request = {"question": question, **({"path": paths[0]} if len(paths) == 1 else {"paths": paths})}
    turn.image_call_id = agent._generate_id()
