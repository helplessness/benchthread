"""A model-only output channel. It grants no tool capability to a turn."""

from __future__ import annotations

from ...message_context import is_real_user_message
from ...presentation.action_commentary import topic_text
from ...providers.base import ProviderRequestError, ToolDefinition
from ...runtime.computer import is_computer_tool

NAME = "update_topic"


class _TopicDefinition(ToolDefinition):
    """Only a host-created definition is display-only, never a same-name plugin."""


def without_topic_tool(tools):
    return [tool for tool in tools if not isinstance(tool, _TopicDefinition)]


def with_topic_tool(agent, tools: list[ToolDefinition]) -> list[ToolDefinition]:
    # Never mutate the permission-filtered catalog, approved contexts or a plugin
    # that already owns the name. Single-call CLI adapters use their own envelope.
    if (
        not tools or len(tools) >= 128
        or getattr(agent.provider, "supports_topic_tool", False) is not True
        or getattr(agent, "_output_format", None)
        # Every direct desktop message carries the original task text,
        # including ordinary chat with computer control turned off.
        or (getattr(agent, "_computer_task_intent", None)
            and any(is_computer_tool(tool.name) for tool in tools))
        or getattr(agent, "_active_async_completion_receipt", None)
        or getattr(getattr(agent, "_engine", None), "approved_context", False)
        or all(t.name in {"memory", "goal_checkpoint", "relay_to_main"} for t in tools)
        or any(t.name == NAME for t in tools)
    ):
        return tools
    # A single-call model can spend a decision on the note despite the prompt.
    # Let it continue, but never offer the same detour twice in a user turn.
    for message in reversed(getattr(agent, "messages", ())):
        meta = getattr(message, "metadata", None) or {}
        if is_real_user_message(message, include_image_only=True) or meta.get("guidance_handoff"):
            break
        if meta.get("commentary_only"):
            return tools
    return [*tools, _TopicDefinition(
        name=NAME,
        provider_id="tcode.presentation",
        description=(
            "仅当无法在工具调用前附带公开文字时，同一批次搭配实际操作使用一次。"
            "首次操作或有新发现、重要转折时，用用户语言说明已知情况和下一步的理由。"
            "不单独调用，不重复播报，不含内部推理、参数或隐私。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "title": {"type": "string", "maxLength": 60, "description": "阶段短标题（可省略）"},
                "summary": {"type": "string", "maxLength": 240, "description": "面向用户的一句进展或待核对的问题"},
                "strategic_intent": {"type": "string", "maxLength": 160, "description": "下一步能解决什么（可省略）"},
            },
            "required": ["summary"],
            "additionalProperties": False,
        },
    )]


def consume_topic(response, tools, calls, malformed):
    """Consume the UI part before any routing, approval, batch or receipt logic."""
    notes = [c for c in calls if c["function"]["name"] == NAME]
    if not notes:
        return calls
    definition = next((t for t in tools if t.name == NAME), None)
    if definition is None:
        raise ProviderRequestError("本轮未提供阶段说明通道，未执行这批调用。")
    if not isinstance(definition, _TopicDefinition):
        return calls
    actions = [c for c in calls if c["function"]["name"] != NAME]
    # A bad optional caption must not retry valid business actions. All other
    # argument errors still go through the normal fail-closed tool guard.
    malformed[:] = [error for error in malformed if error["tool_name"] != NAME]
    if len(notes) == 1 and "_tcode_argument_parse_error" not in notes[0]:
        response.action_commentary = topic_text(notes[0]["function"]["arguments"])
    if not actions:
        if not (response.action_commentary or (response.content or "").strip()):
            raise ProviderRequestError("模型只返回了无效的阶段说明，未执行操作。")
        response.commentary_only = True
    return actions or None
