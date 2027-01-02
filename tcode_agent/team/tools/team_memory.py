"""Tools: team_memory_write + team_memory_read for Manager long-term memory."""

from typing import Any, Optional

from ...tools.base import Tool, ToolContext, ParameterSchema
from ...types import ToolResult
from ...memory.service import MemoryServiceError, ScopedMemoryService
from ...memory.usage import public_fields
from ...tools.builtin.memory_write import write_memory


def _resolve_memory_scope(context: ToolContext) -> tuple[str, str, str]:
    extra = context.extra or {}
    shared_memory_key = str(
        extra.get("shared_memory_key") or extra.get("worker_memory_key") or ""
    ).strip()
    if shared_memory_key:
        source = str(extra.get("shared_memory_source") or "").strip()
        if not source:
            source = f"worker:{context.agent}"
        return "worker", shared_memory_key, source
    return "team", context.session_id, "manager"


# ── Write ──────────────────────────────────────────────────────────────────

class TeamMemoryWriteParameters(ParameterSchema):
    action: str = "write"
    memory_id: Optional[str] = None
    expected_revision: Optional[str] = None
    expires_at: Optional[str] = None
    helpful: Optional[bool] = None
    content: Optional[str] = None
    tags: Optional[str] = None  # comma-separated
    task_type: Optional[str] = None
    goal: Optional[str] = None
    constraints: Optional[str] = None
    decision: Optional[str] = None
    outcome: Optional[str] = None
    confidence: Optional[float] = None
    toolchain: Optional[str] = None
    failure_reason: Optional[str] = None


class TeamMemoryWriteTool(Tool):
    @property
    def id(self) -> str:
        return "team_memory_write"

    @property
    def description(self) -> str:
        return """将重要信息写入团队长期记忆（持久化存储，跨会话可见）。

参数：
- action 默认为 write，update 替换正文和结构化字段，feedback 提交 helpful 布尔值
- 更新或反馈时传入 team_memory_read 返回的 memory_id 和 expected_revision
- expires_at 可选，使用带时区的 ISO 8601 时间，更新时传空字符串可移除期限
- content: 要记忆的内容（决策、Worker 结论、项目背景等）
- tags: 可选，逗号分隔的标签（如 "worker_result,researcher"）
- 也支持结构化字段：task_type / goal / constraints / decision / outcome / confidence / toolchain / failure_reason

用途示例：
- 记录 Worker 完成任务的关键结论
- 保存项目关键决策
- 记录用户偏好和约束条件"""

    @property
    def parameters(self) -> type:
        return TeamMemoryWriteParameters

    async def execute(self, args: dict[str, Any], context: ToolContext) -> ToolResult:
        parsed = TeamMemoryWriteParameters(**args)
        workdir = (context.extra or {}).get("workdir", "") or ""
        scope_kind, scope_key, source = _resolve_memory_scope(context)
        tags = [t.strip() for t in (parsed.tags or "").split(",") if t.strip()]
        constraints = [t.strip() for t in (parsed.constraints or "").split(",") if t.strip()]
        toolchain = [t.strip() for t in (parsed.toolchain or "").split(",") if t.strip()]

        content = (parsed.content or "").strip()
        outcome = parsed.outcome or content
        try:
            result = await write_memory(
                ScopedMemoryService(workdir), parsed, scope=scope_kind, scope_key=scope_key,
                source=source, content=outcome, tags=tags if parsed.tags is not None else None,
                structured=dict(
                    goal=parsed.goal or content, task_type=parsed.task_type or "",
                    constraints=constraints, decision=parsed.decision or "", outcome=outcome,
                    confidence=float(parsed.confidence or 0.0), toolchain=toolchain,
                    failure_reason=parsed.failure_reason or "",
                ),
            )
        except (ValueError, MemoryServiceError) as exc:
            return ToolResult(title="team_memory_write", output="", error=str(exc))
        if parsed.action == "feedback":
            return ToolResult(title="team_memory_write", output="已提交记忆反馈", metadata=result)
        entry = result["entry"]
        return ToolResult(
            title="team_memory_write",
            output=f"已记忆（id={entry['id']} revision={entry['revision']}）{entry['content'][:120]}",
            metadata={"id": entry["id"], "scope": scope_kind, "scope_key": scope_key,
                      "revision": entry["revision"], "previous_revision": entry["previous_revision"],
                      "expires_at": entry["expires_at"]},
        )

    @classmethod
    def register(cls) -> None:
        from ...tools.registry import ToolRegistry
        ToolRegistry.register(cls())


# ── Read ───────────────────────────────────────────────────────────────────

class TeamMemoryReadParameters(ParameterSchema):
    query: Optional[str] = None
    limit: Optional[int] = 20
    task_type: Optional[str] = None
    goal: Optional[str] = None
    level: Optional[str] = "l1"
    filters: Optional[dict[str, Any]] = None


class TeamMemoryReadTool(Tool):
    @property
    def id(self) -> str:
        return "team_memory_read"

    @property
    def description(self) -> str:
        return """读取团队长期记忆。

参数：
- query: 可选搜索关键词，留空则返回最新记录
- task_type: 可选任务类型过滤
- goal: 可选目标文本，用于相似召回
- limit: 返回条数（默认 20）"""

    @property
    def parameters(self) -> type:
        return TeamMemoryReadParameters

    async def execute(self, args: dict[str, Any], context: ToolContext) -> ToolResult:
        parsed = TeamMemoryReadParameters(**args)
        workdir = (context.extra or {}).get("workdir", "") or ""
        scope_kind, scope_key, _ = _resolve_memory_scope(context)
        query = " ".join(v for v in (parsed.goal, parsed.query) if v)
        try:
            items = await ScopedMemoryService(workdir).query_entries(
                scope=scope_kind, scope_key=scope_key, source=context.agent,
                query=query, limit=parsed.limit or 20, level=parsed.level or "l1",
                related=bool(query or parsed.task_type), task_type=parsed.task_type, filters=parsed.filters,
            )
        except (ValueError, MemoryServiceError) as exc:
            return ToolResult(title="team_memory_read", output="", error=str(exc))
        if not items:
            return ToolResult(title="team_memory_read", output="（暂无团队记忆）",
                              metadata={"items": [], "count": 0, "scope": scope_kind, "scope_key": scope_key})

        lines = []
        for e in items:
            tag_txt = f"  [tags: {', '.join(e.tags)}]" if e.tags else ""
            structured = []
            if e.task_type:
                structured.append(f"task_type={e.task_type}")
            if e.goal:
                structured.append(f"goal={e.goal[:80]}")
            if e.confidence:
                structured.append(f"confidence={e.confidence}")
            if e.toolchain:
                structured.append(f"toolchain={','.join(e.toolchain[:5])}")
            structured_txt = f"  [{'; '.join(structured)}]" if structured else ""
            score = f" score={e.score:.3f}" if e.score is not None else ""
            lines.append(f"• [{e.source}] (id={e.id} revision={e.revision}{score}) {e.content}{tag_txt}{structured_txt}")
        return ToolResult(
            title=f"team_memory_read ({len(items)} 条)",
            output="\n".join(lines),
            metadata={"count": len(items), "scope": scope_kind, "scope_key": scope_key,
                      "items": [dict(id=e.id, content=e.content, expires_at=e.expires_at,
                                     previous_revision=e.previous_revision, **public_fields(e)) for e in items]},
        )

    @classmethod
    def register(cls) -> None:
        from ...tools.registry import ToolRegistry
        ToolRegistry.register(cls())
