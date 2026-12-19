"""Recovery for GUI proposals. No tool calls, observations or images are retried here."""
from __future__ import annotations

import asyncio

from ..runtime.computer import is_computer_tool


def transport_failure(exc):
    """Accept transport exceptions and explicit temporary server errors only."""
    # Respect the existing caller deadline, rate limiting and cancellations.
    if isinstance(exc, ConnectionError):
        return True
    return getattr(exc, "status_code", None) in (500, 502, 503, 504)


async def propose_text(request, can_retry):
    """Retry once inside the caller's deadline, before any streamed proposal escapes."""
    try:
        return await request()
    except Exception as exc:
        if not transport_failure(exc) or not can_retry():
            raise
        await asyncio.sleep(0.12)
        if not can_retry():
            raise
    return await request()


class GuiRounds:
    """Count fully refused rounds separately from dispatched but unverified actions."""
    def __init__(self):
        self.refused = 0
        self.skip_tail = False

    def record(self, name, result, *, first):
        meta = result.metadata or {}
        gui = is_computer_tool(name) or name == "browser"
        # A failed fill must not be followed by Enter from the same reply.
        self.skip_tail = gui and bool(result.error or meta.get("computer_feedback_error")
                                      or meta.get("outcome_unknown") or meta.get("execution_skipped")
                                      or meta.get("permission_denied") or meta.get("computer_verification_pending"))
        refused = (first and self.skip_tail and result.error and not meta.get("outcome_unknown")
                   and not meta.get("computer_dispatched") and not meta.get("known_action_receipt")
                   and (meta.get("execution_skipped") or meta.get("permission_denied")
                        or (meta.get("computer_audit") or {}).get("status") == "rejected"
                        or (meta.get("desktop_browser") and meta.get("error_code") in {
                            "stale_ref", "ambiguous_selector", "browser_history_unavailable",
                            "human_review_required", "browser_human_control_active",
                        })))
        self.refused = self.refused + 1 if refused else 0
        if self.refused >= 3:
            result.metadata = {**meta, "gui_refused_rounds": self.refused,
                               "terminal_tool_error": True, "retryable": False}
