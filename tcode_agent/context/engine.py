"""Context engine abstraction layered on top of the existing compaction runtime."""

from __future__ import annotations

from abc import ABC, abstractmethod


class ContextEngine(ABC):
    name: str = "context-engine"

    @abstractmethod
    async def maybe_compact(self, *, session, provider, on_start=None):
        """Run compaction or return None when no compaction is needed."""


class SessionCompactionContextEngine(ContextEngine):
    name = "session-compaction"

    async def maybe_compact(self, *, session, provider, on_start=None):
        from ..session.compaction import SessionCompaction, CompactionConfig

        model_context_limit = CompactionConfig.context_limit(provider)
        config = CompactionConfig.from_env()
        return await SessionCompaction.auto_compact(
            session=session,
            provider=provider,
            model_context_limit=model_context_limit,
            config=config,
            on_start=on_start,
        )


class AssemblyFirstContextEngine(ContextEngine):
    """Keep the audit transcript intact and let ModelContextBuilder slice input.

    ModelContextBuilder remains the normal per-request selector.  When the
    configured pressure threshold is crossed, whole-session compaction creates
    a continuation summary and retains recent turns so long tasks can proceed.
    """

    name = "model-context-assembly"

    async def maybe_compact(self, *, session, provider, on_start=None):
        # A site model is authorized for a single exact request. Never
        # spend that approval on an auxiliary summary or a scheduler check.
        if (str(getattr(provider, "model_ref", "")).startswith("site:")
                or (getattr(session, "metadata", {}) or {}).get("scheduled_task_session")):
            return None
        return await SessionCompactionContextEngine().maybe_compact(
            session=session,
            provider=provider,
            on_start=on_start,
        )


def get_default_context_engine() -> ContextEngine:
    return AssemblyFirstContextEngine()
