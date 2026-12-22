"""Conditional delivery is derived from the current execution, never the answer text."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path

from ..runtime.read_material import NamedReads, local_receipt_path, partial_read
from ..types import ToolState


@dataclass(frozen=True)
class ResultEvidence:
    confirmed: bool = False
    observation: str | None = None


def _snapshot(call) -> str | None:
    """Only compare fresh, complete, read-only observations. Keep no raw inputs in the scheduler."""
    meta = call.metadata or {}
    args = call.arguments or {}
    value = call.output
    if (call.state != ToolState.COMPLETED or call.error or call.compacted_at
            or not isinstance(value, str) or not isinstance(meta, dict) or not isinstance(args, dict)
            or any(meta.get(k) for k in ("truncated", "prefixOmitted", "hasMore", "next_offset",
                                        "partial", "source_route_unavailable", "error"))
            or meta.get("context_source_complete") is False):
        return None
    if call.tool_name == "read":
        if partial_read(call) or meta.get("truncated") is not False or meta.get("hasMore") is not False:
            return None
    elif call.tool_name == "glob":
        if type(meta.get("count")) is not int or meta["count"] != len(value.splitlines()):
            return None
    elif call.tool_name == "grep":
        if meta.get("complete") is not True:
            return None
    elif call.tool_name == "webfetch":
        if (not args.get("url") or args.get("offset") or args.get("document_id") or args.get("view")
                or meta.get("truncated") is not False or not value):
            return None
    else:
        return None
    try:
        raw = json.dumps([call.tool_name, args, value], ensure_ascii=False, sort_keys=True, allow_nan=False)
        return sha256(raw.encode()).hexdigest()
    except (TypeError, ValueError, UnicodeError):
        return None


def _matches_readback(call, instruction: str, workdir: str, output: str) -> bool:
    """Verify a literal delivery from a complete named read without opening any files."""
    if not workdir or not output.strip() or call.tool_name != "read":
        return False
    try:
        root = Path(workdir).resolve()
        named = NamedReads(root, instruction)
        if not local_receipt_path(root, call) or not named.add(call) or not named.complete():
            return False
    except (OSError, ValueError, TypeError, RuntimeError):
        return False
    # read prefixes each complete line with a consecutive 1-based number.
    lines = call.output.split("\n")
    if not all(line.startswith(f"{n}: ") for n, line in enumerate(lines, start=1)):
        return False
    original = "\n".join(line.partition(": ")[2] for line in lines)
    return original.strip() == output.strip()


def agent_evidence(agent, message_id: str, *, instruction="", workdir="", output="") -> ResultEvidence:
    """Reuse the outcome guard and the actual tool receipts of this specific scheduled turn."""
    try:
        return _turn_evidence(agent, message_id, instruction, workdir, output)
    except (AttributeError, TypeError, ValueError, KeyError, RecursionError):
        # A legacy or malformed receipt cannot turn successful work into a failed run.
        return ResultEvidence()


def _turn_evidence(agent, message_id, instruction, workdir, output):
    validation = getattr(agent, "_last_outcome_validation", None)
    if (not isinstance(validation, dict) or validation.get("verdict") != "pass"
            or any(validation.get(k) for k in ("needs_user_confirmation", "failed_criteria", "findings",
                                             "missing_deliverables", "unsupported_claims", "warnings"))):
        return ResultEvidence()
    messages = agent.messages
    start = next((i for i, m in enumerate(messages) if m.role == "user" and m.id == message_id), None)
    if start is None:
        return ResultEvidence()
    snapshots = []
    receipts = []
    comparable = True
    for message in messages[start + 1:]:
        if (message.error or message.role == "user" or any((message.metadata or {}).get(k)
                for k in ("unverified_delivery", "validation_warnings", "unverified_tool_use"))):
            return ResultEvidence()
        if message.role != "tool":
            continue
        if not message.tool_calls:
            return ResultEvidence()
        for call in message.tool_calls:
            if call.error or call.state != ToolState.COMPLETED or (call.metadata or {}).get("truncated"):
                return ResultEvidence()
            receipts.append(call)
            key = _snapshot(call)
            if key is None:
                comparable = False
            else:
                snapshots.append(key)
    if validation.get("verification_status") not in ("VERIFIED", "NOT_REQUIRED"):
        # Without the optional outcome guard, a completed turn can have only the
        # engine's fallback status. Independently verify an exact readback in that
        # case. Never override a validator's verdict or change the chat's score.
        from ..guard import outcome_guard_enabled

        if (outcome_guard_enabled() or not comparable or len(receipts) != 1
                or validation.get("validator") != "terminal_fallback"
                or validation.get("verification_status") != "UNVERIFIED"
                or not _matches_readback(receipts[0], instruction, workdir, output)):
            return ResultEvidence()
    # Parallel read order is irrelevant. Repetitions and scope changes remain significant.
    observation = sha256("".join(sorted(snapshots)).encode()).hexdigest() if comparable and snapshots else None
    return ResultEvidence(confirmed=True, observation=observation)


def notification_decision(
    policy: str, status: str, evidence: ResultEvidence | None, previous: str | None,
) -> tuple[bool, str, str | None]:
    """Return whether to notify, the audit reason and the next comparison baseline."""
    if status != "succeeded":
        return True, "exception", None
    if policy == "always":
        return True, "always", None
    if not isinstance(evidence, ResultEvidence) or not evidence.confirmed:
        return True, "uncertain", None
    if policy == "on_error":
        return False, "normal", None
    key = evidence.observation
    if policy != "on_change" or not key:
        return True, "no_comparison", None
    if not previous:
        return True, "first", key
    return (False, "unchanged", key) if key == previous else (True, "changed", key)
