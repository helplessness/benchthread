"""EvidenceWrite tool - persist cited evidence for workflows and reports."""

import asyncio
from typing import Any

from ...evidence import EvidenceRecord, EvidenceStore, build_evidence_record
from ...evidence.presentation import citation_metadata
from ...types import ToolResult
from ..base import ParameterSchema, Tool, ToolContext


class EvidenceWriteParameters(ParameterSchema):
    content: str = ""
    bookmark_ids: list[str] | None = None
    kind: str | None = "note"
    title: str | None = ""
    source_type: str | None = ""
    source_id: str | None = ""
    source_path: str | None = ""
    locator: str | None = ""
    claims: list[str] | None = None
    entities: list[str] | None = None
    citations: list[dict[str, Any]] | None = None
    tags: list[str] | None = None
    confidence: float | None = 0.0
    workflow_run_id: str | None = ""
    stage_id: str | None = ""
    artifact_refs: dict[str, Any] | None = None
    metadata: dict[str, Any] | None = None


class EvidenceWriteTool(Tool):
    @property
    def id(self) -> str:
        return "evidence_write"

    @property
    def description(self) -> str:
        return """Store a reusable evidence record with a stable citation marker.

Use this for paper facts, table rows, figure observations, workflow artifacts,
MCP job outputs, and review findings that downstream stages should cite.
The returned marker has the form [evidence:<id>] and can be used in reports or
workflow validation. When the user explicitly asks to bookmark cited sources,
pass only bookmark_ids (1–50 existing evidence IDs in this workspace).
That action saves pointers only. Never rewrite the answer as primary evidence."""

    @property
    def parameters(self) -> type:
        return EvidenceWriteParameters

    async def execute(self, args: dict[str, Any], context: ToolContext) -> ToolResult:
        parsed = EvidenceWriteParameters(**args)
        workdir = context.extra.get("workdir") if context.extra else None
        if parsed.bookmark_ids is not None:
            ids = list(dict.fromkeys(parsed.bookmark_ids))
            # Some callers materialize the schema defaults before invoking a tool.
            extra = parsed.model_dump(exclude_defaults=True, exclude={"bookmark_ids"})
            if (not workdir or not 1 <= len(ids) <= 50 or not all(0 < len(i) <= 512 for i in ids)
                    or args.keys() - EvidenceWriteParameters.model_fields.keys()
                    or any(v not in ("", [], None, {}) for v in extra.values())):
                return ToolResult(title="未收藏", output="收藏时仅提供当前工作区的 1–50 个证据编号。",
                                  error="invalid bookmark request")

            def pin():
                records = EvidenceStore.get_many(ids, workdir=workdir)
                if len(records) != len(ids):
                    raise ValueError("引用缺失，请重新查看来源。")
                return EvidenceStore.bookmark_many({k:records[k].source_version for k in ids},workdir=workdir)

            try:
                pinned = await asyncio.to_thread(pin)
            except ValueError as e:
                return ToolResult(title="未收藏", output=str(e), error="unavailable evidence")
            return ToolResult(title="已收藏原文",output=f"已收藏 {len(pinned)} 条到证据库，Wiki 未修改。",
                              metadata={"bookmarked": pinned, "count": len(pinned)})
        if not parsed.content.strip():
            return ToolResult(title="未保存", output="请提供证据内容或已有证据编号。", error="empty evidence")

        def save() -> EvidenceRecord:
            record = build_evidence_record(
                content=parsed.content,
                kind=parsed.kind or "note",
                title=parsed.title or "",
                source_type=parsed.source_type or "",
                source_id=parsed.source_id or "",
                source_path=parsed.source_path or "",
                locator=parsed.locator or "",
                claims=parsed.claims or [],
                entities=parsed.entities or [],
                citations=parsed.citations or [],
                tags=parsed.tags or [],
                confidence=parsed.confidence or 0.0,
                workflow_run_id=parsed.workflow_run_id or "",
                stage_id=parsed.stage_id or "",
                artifact_refs=parsed.artifact_refs or {},
                source_agent=context.agent,
                metadata=parsed.metadata or {},
                workdir=workdir,
            )
            return EvidenceStore.add(record, workdir=workdir)

        saved = await asyncio.to_thread(save)
        return ToolResult(
            title="Evidence saved",
            output=f"Saved evidence {saved.evidence_id}. Cite it as {saved.citation_marker}",
            metadata=citation_metadata(saved),
        )

    @classmethod
    def register(cls):
        from ..registry import ToolRegistry

        ToolRegistry.register(cls())
