"""Complete Codex CLI adapter composition entry point.

Codex-specific invocation and capabilities live in ``definition.py``.  The
controlled process lifecycle, handoff delivery and JSONL event mapping are
provided by ``ExternalHarnessBackend`` and its shared drivers.
"""

from __future__ import annotations

from tcode_agent.adapters.external_harness import BuiltinHarnessBackend


class CodexCliHarnessAdapter(BuiltinHarnessBackend):
    """Codex JSONL adapter registered as the ``codex-cli`` backend."""

    RUNTIME_ID = "codex-cli"


__all__ = ["CodexCliHarnessAdapter"]
