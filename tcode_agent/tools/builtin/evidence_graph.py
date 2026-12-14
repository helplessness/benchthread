"""EvidenceGraph tool - inspect relationships between evidence records."""

import asyncio
from typing import Any

from ...evidence import EvidenceStore, format_evidence_graph
from ...evidence.presentation import filter_evidence_graph
from ...types import ToolResult
from ..base import ParameterSchema, Tool, ToolContext


class EvidenceGraphParameters(ParameterSchema):
    evidence_id: str | None = ""
    query: str | None = ""
    depth: int | None = 1
    limit: int | None = 60
    persist: bool | None = True
    include_semantic_hints: bool | None = False


class EvidenceGraphTool(Tool):
    @property
    def id(self) -> str:
        return "evidence_graph"

    @property
    def description(self) -> str:
        return """Build or inspect the workspace evidence provenance graph.

Use this to see how evidence records connect to sources, anchors, workflow
stages, and artifacts. Paper Wiki owns claims and semantic relationships;
include_semantic_hints is a compatibility/debug option only."""

    @property
    def parameters(self) -> type:
        return EvidenceGraphParameters

    async def execute(self, args: dict[str, Any], context: ToolContext) -> ToolResult:
        parsed = EvidenceGraphParameters(**args)
        workdir = context.extra.get("workdir") if context.extra else None
        if parsed.evidence_id:
            graph = await asyncio.to_thread(EvidenceStore.graph_neighborhood,
                parsed.evidence_id,
                workdir=workdir,
                depth=parsed.depth or 1,
                limit=parsed.limit or 60,
                include_semantic_hints=bool(parsed.include_semantic_hints),
            )
        else:
            graph = await asyncio.to_thread(EvidenceStore.build_graph,
                workdir=workdir,
                persist=bool(parsed.persist),
                include_semantic_hints=bool(parsed.include_semantic_hints),
            )
            query = str(parsed.query or "").strip().lower()
            if query:
                graph = filter_evidence_graph(graph, query, limit=parsed.limit or 60, include_neighbors=True)
                graph["query"] = query

        return ToolResult(
            title="Evidence graph",
            output=format_evidence_graph(graph),
            metadata=graph,
        )

    @classmethod
    def register(cls):
        from ..registry import ToolRegistry

        ToolRegistry.register(cls())
