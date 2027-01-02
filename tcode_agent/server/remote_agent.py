"""A turn-local native Agent with a positively scoped remote context.

The existing harness owns the decision / tool loop. The admitting surface owns
the durable chat and draft. Only a verified tool call can extend the signed
initial inputs. Ambient prompts, plugin catalogs and background jobs never do.
"""
from __future__ import annotations

import asyncio
from contextlib import aclosing
from dataclasses import replace

from ..agent.agent import Agent
from ..agent.agents import BuiltinAgents
from ..harness.engine import AgentHarnessEngine
from ..harness.model.response import decode_tool_calls
from ..protocol.inference import RequestBody, canonical, decode, digest, LIMIT
from ..providers import site
from ..providers.factory import create_site_provider
from ..research.citations import knowledge_prompt, resolve_read_handle
from ..runtime.telemetry import redact_telemetry_text, redact_telemetry_value
from ..task.outcome_contract import OutcomeContract
from ..tools.registry import ToolRegistry
from ..types import Message, ToolResult
from .inference_sources import KnowledgeQuery, MemoryQuery, conversation_scope, source_tools


def assistant_context(target, body, selection, *, used_sources=False):
    # A file turn can be referenced again only through a new explicit selection.
    if not selection.agent or selection.files or selection.history or not selection.conversation:
        return {}
    return {"dialogue": conversation_scope(target), "used_sources": used_sources,
            "inference_id": body.inference_id}


def request_for(body, index, messages):
    # Each new *model call* has its own stable receipt. A continuation
    # cannot be used to retry an ambiguous previous model call.
    rid = digest(["inference-step", body.inference_id, index])[7:39]
    wire = body.model_dump(exclude_none=True) | {"inference_id": rid, "messages": messages}
    if len(canonical(wire)) > LIMIT:
        raise site.InferenceError("too_large")
    return RequestBody.model_validate(wire)


class ScopedEngine(AgentHarnessEngine):
    approved_context = True

    async def _prepare_turn(self, user_message, output_format, outcome_contract):
        user = self.agent.user
        self._active_guidance_turn_id = "turn-" + user.id
        self.agent.messages = [user]
        contract = OutcomeContract.compile(user_message)
        contract.max_repair_attempts = 0
        contract.semantic_validation = "never"
        self.agent._active_outcome_contract = contract
        return user, 0, contract

    async def _persist_turn_state(self, **kwargs):
        # The owner has already persisted the user message. Intermediate
        # evidence stays transient and must not replace the full chat.
        await self.agent.guard()

    async def _persist_completion_fence(self, **kwargs):
        await self.agent.guard()

    async def _finalize_turn(self, final_message, **kwargs):
        await self.agent.guard()
        self.agent.answer = final_message
        return final_message


class RemoteAgent(Agent):
    def __init__(self, session, user, target, body, *, guard, delta, transport=None,
                 write=None, progress=None, on_step=None):
        info = BuiltinAgents.get("build")
        allowed = tuple(t.name for t in body.tools)
        info = replace(info, tool_scopes=(*info.tool_scopes, allowed), steps=8)
        super().__init__(info, create_site_provider(target, body, digest(body.model_dump(exclude_none=True)),
                                                    transport=transport),
                         session.id, session.workdir, existing_session=session)
        self._engine = ScopedEngine(self)
        self.user = user
        self.target = target
        self.initial = body
        self.wire = body.model_dump(exclude_none=True)["messages"]
        self.guard = guard
        self.delta = delta
        self.progress = progress
        self.on_step = on_step
        self.transport = transport
        self.write = write
        self.answer = None
        self.reply = None
        self.results = {}
        self.executed = set()
        self.used_write = False
        # A text-only phone may reuse ordinary dialogue even if the computer
        # *could* search. Keep derived responses scoped to authorized readers.
        self.used_sources = any(
            (message.metadata or {}).get("used_sources") and
            message.metadata.get("dialogue") == conversation_scope(target)
            for message in session.messages
        ) and any(tool.name != "write" for tool in body.tools)
        self.index = 0
        self._active_client_request_id = user.id

    async def _get_tool_definitions(self):
        return [t.definition() for t in self.initial.tools]

    async def _call_llm(self, tools):
        await self.guard()
        if self.index:
            if not self.reply or not self.reply.tool_calls:
                raise site.InferenceError("outcome_unknown")
            self.wire.append(dict(role="assistant", content=self.reply.content or "", tool_calls=self.reply.tool_calls))
            for call in self.reply.tool_calls:
                key = call["id"]
                if key not in self.results:
                    raise site.InferenceError("permission_denied")
                self.wire.append(dict(role="tool", tool_call_id=key, content=self.results.pop(key)))
            body = request_for(self.initial, self.index, self.wire)
            if self.on_step:
                await self.on_step(body.inference_id)
            self.provider = create_site_provider(self.target, body, digest(body.model_dump(exclude_none=True)),
                                                 transport=self.transport)
        else:
            body = self.initial
        self.index += 1
        self.reply = None
        if not self.transport:
            grant = await site.call("authorize", rid=body.inference_id, target=self.target,
                                    signature=self.provider.signature)
            if grant.get("prior"):
                raise site.InferenceError("duplicate")
        await self.guard()
        self.reply = await self._prompt_builder._provider_chat(
            messages=[m.chat_message() for m in body.messages],
            tools=await self._get_tool_definitions(), on_delta=self.delta)
        calls, invalid = decode_tool_calls(self._prompt_builder, self.reply, await self._get_tool_definitions())
        if invalid:
            raise site.InferenceError("unsupported_input")
        return self.reply.content, calls, self.reply

    async def _execute_tool(self, call):
        await self.guard()
        expected = next((c["function"] for c in (self.reply.tool_calls or []) if c["id"] == call.call_id), None)
        if (not expected or call.call_id in self.executed or expected["name"] != call.tool_name
                or canonical(decode(expected["arguments"])) != canonical(call.arguments)
                or not self.agent_info.permits_tool_name(call.tool_name)):
            raise site.InferenceError("permission_denied")
        self.executed.add(call.call_id)
        if call.tool_name == "write":
            if not self.write or self.used_write:
                raise site.InferenceError("permission_denied")
            self.used_write = True
            result = await self.write(self, call, super()._execute_tool)
            public = result.output if not result.error else "未写入报告。"
        else:
            result, public = await self._read(call)
            self.used_sources = True
        await self.guard()
        self.results[call.call_id] = public
        return result

    async def _read(self, call):
        name, args = call.tool_name, call.arguments
        reader = source_tools().get(name)
        if not reader or type(ToolRegistry.get(name)) is not type(reader):
            raise site.InferenceError("permission_denied")
        try:
            if name == "memory_read":
                query = MemoryQuery.model_validate(args)
                if not query.query.strip():
                    raise ValueError
                call.arguments = query.model_dump() | {"scope": "global"}
            else:
                query = KnowledgeQuery.model_validate(args)
                if query.action == "read":
                    # A read must use a short handle issued in this very turn.
                    if not query.reference or query.question or query.alternatives:
                        raise ValueError
                    resolve_read_handle(query.reference, self.messages)
                elif not query.question.strip() or query.reference:
                    raise ValueError
                call.arguments = query.model_dump()
        except ValueError:
            reason = ("请提供与当前问题相关的关键词，最多查询五条。" if name == "memory_read"
                      else "请提供具体问题，读取正文时仅使用本轮检索返回的来源读取参数。")
            return ToolResult("查询资料", "", error=reason), reason
        if self.progress:
            await self.progress("正在查询记忆" if name == "memory_read" else "正在检索知识库")
        result = await super()._execute_tool(call)
        if result.error:
            return result, "当前查询未获授权或资料暂不可用。"
        if name == "memory_read":
            # Never forward internal revision IDs, retrieval traces, or raw metadata.
            text = "\n".join(item["content"] for item in result.metadata.get("items", [])[:5]
                             if isinstance(item.get("content"), str))
            return result, redact_telemetry_text(text or "无匹配资料。", limit=12000)
        # Use the native citation projection. Preserve complete JSON (including
        # the short read handles) when sanitizing, never ship local references.
        view = decode(knowledge_prompt(result.output, query.action))
        text = canonical(redact_telemetry_value(view)).decode()
        return result, text if len(text) <= 30000 else "来源内容过长，请缩小查询范围。"

    async def respond(self):
        async with aclosing(self.run_stream(self.user.content)) as stream:
            async for _ in stream:
                await self.guard()
        if not self.answer or not self.reply or self.reply.tool_calls or not self.answer.content:
            raise site.InferenceError("outcome_unknown")
        return self.answer.content
