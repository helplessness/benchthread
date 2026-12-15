"""Build a bounded view of named material for local handoff checks."""
from __future__ import annotations

import re
from dataclasses import dataclass

from ..prompt.security import scan_prompt_text
from ..runtime.read_material import MAX_MATERIAL, NamedReads, extra_goal_context
from .evolution import operation, wants_json
from .observations import digest, receipt_state

_READ_ONLY = re.compile(r"只读|仅读取|仅阅读|只需阅读|不要(?:写|修改|改动|创建)|不(?:要)?改(?:动|写)?文件|"
                        r"read.only|do not (?:write|edit|modify)", re.IGNORECASE)
MUTATE = re.compile(r"写入|另存|保存到|直接修改|原地修改|执行命令|提交作业|发布到|"
                     r"\b(?:save to|write to|overwrite|submit job|publish to)\b", re.IGNORECASE)
SENSITIVE = re.compile(r"secret|password|access[_-]?token|api[_-]?key|authorization|私钥|密码|密钥|凭据|"
                        r"-----BEGIN |sk-[a-z0-9-]{15,}|bearer\s+\S+", re.IGNORECASE)


@dataclass(frozen=True)
class Snapshot:
    cue: str
    material: dict[str, str]
    sample: str
    structured: bool


def snapshot(study, messages, visible):
    """No filesystem reads. Reject partial windows, new instructions and any side-effecting trace."""
    query = study.objective
    cue = operation(query)
    if (not cue or not _READ_ONLY.search(query) or len(query) > 2000 or SENSITIVE.search(query)
            or MUTATE.search(query)
            or study.wiki_page or study.inputs.missing_source or not study.start
            or scan_prompt_text(query, source="rsi:request").blocked):
        return None
    if extra_goal_context(study.goal_context.get("goal", {})):
        return None
    material, named = {}, NamedReads(study.library.root, query)
    views = {m.tool_call_id: m for m in visible if m.role == "tool" and m.tool_call_id}
    for msg in reversed(messages):
        if msg.role == "user":
            if msg.id != study.start:
                return None
            break
        if msg.role != "tool":
            continue
        for call in msg.tool_calls or []:
            if receipt_state(call) != "completed":
                return None
            if call.tool_name in {"glob", "goal_checkpoint"}:
                continue
            if call.tool_name != "read":
                return None
            view = views.get(call.call_id)
            name = named.add(call)
            if not name or not view or view.images or view.is_error or not isinstance(view.content, str):
                return None
            content = re.sub(r"^\[目标证据记录标识: [^\n]+\]\n", "", view.content).strip()
            if (not content or len(content) > MAX_MATERIAL or "隔离的" in content or "[read truncated" in content
                    or "[tool output truncated" in content
                    or SENSITIVE.search(content) or scan_prompt_text(content, source="rsi:read").blocked
                    or (name in material and material[name] != content)):
                return None
            material[name] = content
    else:
        return None
    if not named.complete() or sum(map(len, material.values())) > MAX_MATERIAL:
        return None
    # A new session, user wording, order, path or file name alone cannot create a holdout.
    sample = digest(sorted(set(material.values())))
    return Snapshot(cue, material, sample, wants_json(query))
