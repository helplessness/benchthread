"""Bounded inference wire format shared by the device and the site.

The native host forwards these canonical bytes unchanged. No provider options,
identities, paths to files to upload, tool approvals or execution context here.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
import rfc8785

from ..providers.base import ChatMessage, ToolDefinition

PROFILE = "jcs-v1"
ROOT = "/api/v1/inference"
LIMIT = 3 * 1024 * 1024
NAME = r"^[a-zA-Z0-9_-]{1,64}$"
ID = r"^[a-f0-9]{32}$"
SHA = r"^sha256:[a-f0-9]{64}$"


def canonical(data) -> bytes:
    return rfc8785.dumps(data)


def digest(data) -> str:
    return "sha256:" + hashlib.sha256(canonical(data)).hexdigest()


def decode(raw: bytes | str):
    def unique(items):
        result = dict(items)
        if len(result) != len(items):
            raise ValueError("duplicate field")
        return result

    value = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw,
                       object_pairs_hook=unique)
    # Reject non-finite numbers, unsafe integers and lone surrogates, including
    # those in nested parameters, before a receipt can be looked up or saved.
    canonical(value)
    return value


class Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


ReasoningEffort = Literal["none", "minimal", "low", "medium", "high", "xhigh"]


class ReasoningPolicy(Strict):
    efforts: list[ReasoningEffort] = Field(min_length=1, max_length=6)
    default: ReasoningEffort

    @model_validator(mode="after")
    def supported(self):
        if self.default not in self.efforts or len(set(self.efforts)) != len(self.efforts):
            raise ValueError("invalid reasoning policy")
        return self


class Intent(Strict):
    profile: Literal["jcs-v1"]
    inference_id: str = Field(pattern=ID)
    model: str = Field(min_length=1, max_length=200)
    version: str = Field(pattern=SHA)
    purpose: Literal["chat"]


class Permit(Intent):
    digest: str = Field(pattern=SHA)
    catalog_ref: str | None = Field(default=None, pattern=SHA)


class Function(Strict):
    name: str = Field(pattern=NAME)
    arguments: str = Field(min_length=2, max_length=64_000)

    @model_validator(mode="after")
    def valid(self):
        if not isinstance(decode(self.arguments), dict):
            raise ValueError("invalid arguments")
        return self


class Suggestion(Strict):
    id: str = Field(pattern=r"^[a-zA-Z0-9_.:-]{1,160}$")
    function: Function


class Text(Strict):
    role: Literal["system", "user", "assistant", "tool"]
    content: str = Field(max_length=200_000)
    tool_calls: list[Suggestion] | None = Field(default=None, min_length=1, max_length=8)
    tool_call_id: str | None = None
    image: str | None = None

    @model_validator(mode="after")
    def valid(self):
        if (self.tool_calls and self.role != "assistant") or (self.role == "tool") != bool(self.tool_call_id):
            raise ValueError("invalid tool exchange")
        if self.image is not None:
            raw = base64.b64decode(self.image, validate=True)
            if (self.role != "user" or len(raw) > 1_800_000 or len(raw) < 32
                    or not raw.startswith(b"\x89PNG\r\n\x1a\n") or raw[12:16] != b"IHDR"
                    or not all(0 < int.from_bytes(raw[i:i+4], "big") <= 4096 for i in (16, 20))):
                raise ValueError("invalid media")
        return self

    def chat_message(self):
        return ChatMessage(self.role, self.content,
                           tool_calls=[c.model_dump() for c in self.tool_calls] if self.tool_calls else None,
                           tool_call_id=self.tool_call_id,
                           images=[{"data_url": "data:image/png;base64," + self.image}] if self.image else None)


class Tool(Strict):
    name: str = Field(pattern=NAME)
    description: str = Field(max_length=5000)
    parameters: dict

    def definition(self):
        return ToolDefinition(**self.model_dump())


class RequestBody(Intent):
    reasoning_effort: ReasoningEffort | None = None
    messages: list[Text] = Field(min_length=1, max_length=64)
    tools: list[Tool] = Field(max_length=32)
    max_tokens: int = Field(ge=1, le=8192)

    @model_validator(mode="after")
    def valid(self):
        names = {x.name for x in self.tools}
        if len(names) != len(self.tools) or not any(m.role == "user" for m in self.messages):
            raise ValueError("invalid request")
        waiting, used = set(), set()
        for i, m in enumerate(self.messages):
            if m.role == "system" and i:
                raise ValueError("invalid system position")
            if m.role == "tool":
                if m.tool_call_id not in waiting:
                    raise ValueError("unexpected result")
                waiting.remove(m.tool_call_id)
            elif waiting:
                raise ValueError("missing result")
            for call in m.tool_calls or ():
                if call.id in used or call.function.name not in names:
                    raise ValueError("invalid call")
                waiting.add(call.id)
                used.add(call.id)
        if waiting or self.messages[-1].role not in {"user", "tool"}:
            raise ValueError("unfinished messages")
        return self


class Completion:
    """Assemble a single choice. A partial or repeated terminal never yields a tool."""
    def __init__(self, names, *, metered=False):
        self.names = set(names)
        self.metered = metered
        self.usage_seen = False
        self.ambiguous = False
        self.calls = {}
        self.size = 0
        self.visible = False
        self.reason = None
        self.usage = {}

    def feed(self, part):
        text = part.content or ""
        if self.reason and (text or part.tool_calls or part.finish_reason):
            raise ValueError("data after finish")
        self.size += len(text)
        self.visible = self.visible or bool(text.strip())
        if self.size > 200_000:
            raise ValueError("oversize response")
        for delta in part.tool_calls or ():
            index = delta["index"]
            if type(index) is not int or not 0 <= index < 8:
                raise ValueError("invalid tool index")
            call = self.calls.setdefault(index, {"id": "", "function": {"name": "", "arguments": ""}})
            if delta.get("id"):
                if call["id"] and delta["id"] != call["id"]:
                    raise ValueError("tool id changed")
                call["id"] = delta["id"]
            for key in ("name", "arguments"):
                call["function"][key] += delta["function"].get(key) or ""
                if len(call["function"][key]) > 64_000:
                    raise ValueError("oversize call")
        if part.finish_reason:
            self.reason = part.finish_reason
        if self.metered and part.usage is not None:
            # A single authoritative final usage block is required. Never
            # silently replace an earlier count or merge partial estimates.
            if self.usage_seen or not self.reason or not isinstance(part.usage, dict):
                self.ambiguous = True
            self.usage_seen = True
        if self.ambiguous:
            self.usage = {}
        elif part.usage:
            self.usage = {k: v for k, v in part.usage.items() if k in {
                "prompt_tokens", "completion_tokens", "total_tokens"
            } and type(v) is int and 0 <= v < 2**53}

    def finish(self):
        if self.reason != ("tool_calls" if self.calls else "stop") or not (self.visible or self.calls):
            raise ValueError("incomplete stream")
        if set(self.calls) != set(range(len(self.calls))):
            raise ValueError("missing call")
        calls = [Suggestion.model_validate(self.calls[i]) for i in range(len(self.calls))]
        if len({c.id for c in calls}) != len(calls) or any(c.function.name not in self.names for c in calls):
            raise ValueError("unexpected tool")
        return [c.model_dump() for c in calls]
