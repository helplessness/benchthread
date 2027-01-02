"""Bound desktop retries until the host observes the correct target again."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from ...runtime.computer import computer_operation
from ...types import ToolCall, ToolResult
from ..gui_evidence import complete, control, label, scope


def repeated_control(messages, call: ToolCall) -> ToolResult | None:
    """Stop a no-progress replay before delivery, including after AX tokens rotate.

    Only compare named, unique controls in the current user turn. Never use
    this check as permission to retry. Scrolls, keys and positional actions
    have different semantics and retain their existing recovery policies.
    """
    args = call.arguments or {}
    op = computer_operation(call.tool_name, args)
    if (op not in {"set_value", "click_element", "select_option", "open_menu"}
            or not all(isinstance(args.get(k), str) and args[k] for k in ("target_ref", "element_id", "observation_ref"))):
        return None
    target = args.get("target_ref")
    views, last = {}, None
    for msg in messages:
        if msg.role == "user" and not (msg.metadata or {}).get("internal"):
            views, last = {}, None
        if msg.role != "tool":
            continue
        for earlier in msg.tool_calls or ():
            if not isinstance(earlier, ToolCall):
                continue
            meta, sent = earlier.metadata or {}, earlier.arguments or {}
            audit = meta.get("computer_audit") or {}
            if (sent.get("target_ref") == target and audit.get("operation") != "observe"
                    and (meta.get("computer_dispatched") or meta.get("outcome_unknown"))):
                ref = sent.get("observation_ref")
                last = (sent, audit, meta, views.get(ref) if isinstance(ref, str) else None)
            read = meta.get("computer_observation") or meta
            view, stamp = read.get("computer") or {}, read.get("computer_audit") or {}
            if view.get("target_ref") == target and (identity := scope(view, stamp)):
                views[view["observation_ref"]] = (view, identity)
    current = views.get(args.get("observation_ref"))
    if not (last and current and last[3]):
        return None
    sent, audit, meta, (before, source) = last
    now, identity = current
    if (source != identity or audit.get("operation") != op
            or tuple(audit.get(k) for k in ("task_id", "epoch", "generation")) != identity[:3]
            or any(sent.get(k) != args.get(k) for k in ("text", "option", "value", "action", "count"))):
        return None
    old, new = control(before, sent.get("element_id")), control(now, args["element_id"])
    if not old or not new or label(old) != label(new) or old.get("role") != new.get("role"):
        return None
    uncertain = meta.get("outcome_unknown") or meta.get("computer_verification_pending") or meta.get("computer_feedback_error")
    if not uncertain:
        if not (complete(before) and complete(now)) or audit.get("status") != "completed_known":
            return None
        # A repeated page control can be intentional when the actual content
        # changed. A clock elsewhere is no reason to re-enter the same text.
        if op != "set_value" and now["result_fingerprint"] != before["result_fingerprint"]:
            return None
        if op == "set_value" and ("value" not in new or new["value"] not in (old.get("value"), args.get("text"))):
            return None
    return ToolResult(
        title="已拦截重复的后台操作",
        output="此前已尝试操作同一窗口的同一控件，当前证据不足以支持重复。已停止，未再次投递。请按现有回执报告已核实的结果和未完成项。",
        error="computer_control_replay_blocked",
        metadata={"execution_skipped": True, "duplicate_retry_blocked": True, "should_end_turn": True,
                  "retryable": False, "requires_final_summary": True, "tool_loop_terminal": True},
    )


@dataclass(slots=True)
class Recovery:
    attempts: int = 0
    observation_refusals: int = 0
    awaiting_observe: bool = False
    target_ref: str = ""
    observation_ref: str = ""
    validation_key: str = ""
    validation_rounds: int = 0

    def validate(self, tool_call: ToolCall, metadata: dict[str, Any]) -> None:
        """A fresh view permits a new attempt, but the same receipt stays bounded."""
        key = str(metadata.get("computer_action_signature") or "")
        if not key:
            action = {
                k: v
                for k, v in (tool_call.arguments or {}).items()
                if k not in {"observation_ref", "authorization"}
            }
            key = hashlib.sha256(
                json.dumps(action, sort_keys=True).encode()
            ).hexdigest()
        if self.validation_key != key:
            self.validation_rounds = 0
        self.validation_key = key
        self.validation_rounds += 1

    def observe(self, tool_call: ToolCall, metadata: dict[str, Any]) -> None:
        observed = dict(
            (metadata.get("computer_observation") or metadata).get("computer") or {}
        )
        target = str(
            observed.get("target_ref")
            or (tool_call.arguments or {}).get("target_ref")
            or ""
        )
        ref = str(observed.get("observation_ref") or "")
        fresh = bool(
            self.awaiting_observe
            and target
            and target == self.target_ref
            and ref
            and ref != self.observation_ref
        )
        self.awaiting_observe = not fresh
        if fresh:
            self.attempts = 0
            self.observation_refusals = 0
            self.observation_ref = ref


def update(
    chain: Recovery | None,
    tool_call: ToolCall,
    result: ToolResult,
    metadata: dict[str, Any],
) -> Recovery | None:
    """Return the current chain, or clear it after a successful non-observation."""
    recovery = dict(metadata.get("recovery") or {})
    operation = computer_operation(tool_call.tool_name, tool_call.arguments)
    if (
        str(result.error or "").strip()
        and recovery.get("action") == "observe_then_replan"
    ):
        chain = chain or Recovery()
        # A refusal before dispatch can be corrected with the required read.
        # It does not establish that a write occurred or allow automatic replay.
        if result.error == "recovery_observe_required" or (
            metadata.get("computer_argument_rejected")
            and metadata.get("execution_skipped")
        ):
            chain.observation_refusals += 1
        else:
            chain.attempts += 1
        chain.awaiting_observe = True
        chain.target_ref = str((tool_call.arguments or {}).get("target_ref") or "")
        if metadata.get("known_action_receipt"):
            chain.validate(tool_call, metadata)
        metadata["computer_recovery_attempt"] = chain.attempts
        attempt_limit = int(recovery.get("max_attempts") or 0)
        validation_limit = int(recovery.get("max_validation_rounds") or 0)
        if (
            (attempt_limit and chain.attempts >= attempt_limit)
            or (validation_limit and chain.validation_rounds >= validation_limit)
            or chain.observation_refusals >= 2
        ):
            metadata.update(
                should_end_turn=True,
                tool_loop_terminal=True,
                computer_recovery_limit_exceeded=True,
            )
    elif not result.error and (
        operation == "observe"
        or metadata.get("computer_observation")
        or metadata.get("computer_discovery")
    ):
        chain = chain or Recovery()
        chain.observe(tool_call, metadata)
        metadata["computer_recovery_attempt"] = chain.attempts
    elif not str(result.error or "").strip():
        return None
    return chain
