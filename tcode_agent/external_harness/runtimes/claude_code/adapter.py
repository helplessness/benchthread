"""Complete Claude Code adapter composition entry point.

Claude-specific invocation and capabilities live in ``definition.py``.  The
controlled process lifecycle, handoff delivery and stream-json event mapping
are provided by ``ExternalHarnessBackend`` and its shared drivers.
"""

from __future__ import annotations

from tcode_agent.adapters.external_harness import BuiltinHarnessBackend


class ClaudeCodeHarnessAdapter(BuiltinHarnessBackend):
    """Claude stream-json adapter registered as the ``claude-code`` backend."""

    RUNTIME_ID = "claude-code"


__all__ = ["ClaudeCodeHarnessAdapter"]
