"""Complete OpenCode adapter composition entry point.

OpenCode-specific invocation and capabilities live beside this class in
``definition.py``.  ACP framing, process lifecycle, durable session binding,
handoff delivery and normalized event mapping are shared by
``ExternalHarnessBackend``.
"""

from __future__ import annotations

from tcode_agent.adapters.external_harness import BuiltinHarnessBackend


class OpenCodeHarnessAdapter(BuiltinHarnessBackend):
    """OpenCode ACP adapter registered as the ``opencode`` backend."""

    RUNTIME_ID = "opencode"


__all__ = ["OpenCodeHarnessAdapter"]
