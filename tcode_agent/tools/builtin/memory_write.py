"""MemoryWrite tool - persist important memories across sessions."""

from typing import Any

from ...memory.scoped import resolve_memory_scope
from ...memory.service import MemoryConflict, MemoryServiceError, ScopedMemoryService
from ...memory.conventions import transient_request
from ...message_context import latest_user_goal
from ..base import Tool, ToolContext, ParameterSchema
from ...types import ToolResult


class MemoryWriteParameters(ParameterSchema):
    action: str = "write"
    content: str | None = None
    memory_id: str | None = None
    expected_revision: str | None = None
    helpful: bool | None = None
    expires_at: str | None = None
    tags: list[str] | None = None
    scope: str | None = "auto"


async def write_memory(service, parsed, *, scope, scope_key, source, tags, content, structured=None):
    """Share revision checks and actions across the general and team tools."""
    target = dict(scope=scope, scope_key=scope_key, source=source)
    ref = dict(memory_id=parsed.memory_id, expected_revision=parsed.expected_revision)
    if parsed.action == "feedback":
        return await service.feedback(**target, **ref, helpful=parsed.helpful)
    fields = dict(content=content, tags=tags, expires_at=parsed.expires_at, structured=structured)
    if parsed.action == "update":
        return await service.update(**target, **ref, **fields)
    if parsed.action != "write" or parsed.memory_id or parsed.expected_revision or parsed.helpful is not None:
        raise ValueError("Use action=update or action=feedback for an existing memory")
    return await service.put(**target, **fields)


class MemoryWriteTool(Tool):
    @property
    def id(self) -> str:
        return "memory_write"

    @property
    def description(self) -> str:
        return """Store a memory in the appropriate namespace.
Use global only for durable user/project preferences or explicit long-term decisions.

Parameters:
- action: write (default), update (replace body and structured fields), or feedback
- memory_id and expected_revision: required for update and feedback, from the original read receipt
- helpful: true or false for feedback only
- expires_at: optional ISO 8601 timestamp with timezone, empty to remove expiry on update
- content: memory text to store
- tags: optional list of tags (e.g. [\"preference\", \"project\"])
- scope: auto | global | team | worker | session

Default scope:
- primary -> global
- manager -> team
- worker / helper -> worker
- subagent -> session"""

    @property
    def parameters(self) -> type:
        return MemoryWriteParameters

    async def execute(self, args: dict[str, Any], context: ToolContext) -> ToolResult:
        parsed = MemoryWriteParameters(**args)
        workdir = context.extra.get("workdir") if context.extra else None
        request = (context.extra or {}).get("__memory_request__")
        saved = None
        try:
            resolved = await resolve_memory_scope(
                context,
                scope=parsed.scope,
                for_write=True,
            )
            if (resolved.resolved_scope == "global" and parsed.action in {"write", "update"}
                    and transient_request(latest_user_goal(context.messages))):
                raise ValueError("本轮要求仅临时使用或不保存，未写入项目记忆。")
            service = ScopedMemoryService(workdir)
            if request:
                if (parsed.action != "write" or parsed.scope != "global" or parsed.content != request.body
                        or parsed.memory_id or parsed.expected_revision or parsed.expires_at
                        or parsed.tags or parsed.helpful is not None):
                    raise ValueError("memory_request_changed")
                result = await service.save_explicit(request, source=context.agent)
                saved = result["entry"]
                if not await service.verify_explicit(request, saved, source=context.agent):
                    raise ValueError("memory_readback_mismatch")
            else:
                result = await write_memory(
                    service, parsed,
                    scope=resolved.resolved_scope,
                    scope_key=resolved.scope_key,
                    content=parsed.content,
                    tags=parsed.tags,
                    source=resolved.source or context.agent,
                )
        except MemoryConflict as exc:
            return ToolResult(title="Memory write", output="", error=str(exc),
                              metadata={"memory_conflict": str(exc)})
        except (ValueError, MemoryServiceError) as exc:
            if request and saved is not None:
                return ToolResult(title="Memory write", output="", error="memory_readback_failed",
                                  metadata={"readback_failed": True})
            return ToolResult(title="Memory write", output="", error=str(exc))
        if parsed.action == "feedback":
            return ToolResult(title="Memory feedback", output="Memory feedback recorded.", metadata=result)
        entry = result["entry"]
        return ToolResult(
            title=f"Memory saved [{resolved.resolved_scope}]",
            output=f"Saved {resolved.resolved_scope} memory {entry['id']} (revision={entry['revision']}): {entry['content']}",
            metadata={
                **({"verified": True, "memory_operation": (
                    ("update" if request.correct else "write") if result.get("operation_id") else "unchanged"
                )} if request else {}),
                "id": entry["id"],
                "revision": entry["revision"],
                "previous_revision": entry["previous_revision"],
                "expires_at": entry["expires_at"],
                "content": entry["content"],
                "tags": entry["tags"],
                "created_at": entry["created_at"],
                "updated_at": entry.get("updated_at", ""),
                "source": entry.get("source", ""),
                "scope": resolved.resolved_scope,
                "requested_scope": resolved.requested_scope,
                "scope_key": resolved.scope_key,
            },
        )

    @classmethod
    def register(cls):
        from ..registry import ToolRegistry

        ToolRegistry.register(cls())
