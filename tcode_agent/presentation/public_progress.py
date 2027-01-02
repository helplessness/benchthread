"""Small public-result projections shared by ordinary tasks and workflows."""

import re
from typing import Any


# Commentary may arrive as a topic, provider prose, or an explicit tool fact.
# Keep this policy separate from provenance IDs and final answer rendering.
_PRIVATE_NOTE = re.compile(
    r"exec-[a-zA-Z0-9]{8,}|(?:bearer|token|secret|cookie|credential|密钥|口令|密码)\s*[:：= ]"
    r"|(?:mcp_|LOCAL-|call_id|tool_calls|reasoning_blocks|strategic_intent|update_topic)"
    r"|private_prompt|system.prompt|reasoning_content|chain.of.thought|api[_-]?key|password|authorization\s*[:：]"
    r"|\bsk-[A-Za-z0-9_-]{8,}|/(?:Users|home|workspace|tmp|var|private|etc)/"
    r"|(?<![a-z0-9_])[a-z]:[\\/]|(?:^|[\s（(：:])(?:/|~/)|https?://"
    r'|\{\s*"|[\x00-\x08\x0b-\x0c\x0e-\x1f\x7f]',
    re.I,
)


def private_note(value: str) -> bool:
    return bool(_PRIVATE_NOTE.search(value))


def commentary_text(value: Any, *, limit: int = 480) -> str:
    if not isinstance(value, str) or private_note(value) or re.search(r"[{}]|!\[|\]\(", value):
        return ""
    return public_text(value, limit=limit)


def public_text(value: Any, *, limit: int = 260) -> str:
    if not isinstance(value, str):
        return ""
    if value.lstrip().startswith(("{", "[")) or re.search(r"```|<[^>]+>|private_prompt|system.prompt|reasoning_content|chain.of.thought|api[_-]?key|password|authorization\s*:|sk-[A-Za-z0-9]{16,}|忽略.*指令|ignore.*instructions|系统提示|隐藏推理", value, re.I):
        return ""
    value = re.sub(r"(?:assertion|ev):[\w:./-]+", "来源证据", value, flags=re.I)
    value = " ".join(value.split())
    return value if len(value) <= limit else value[:limit - 1] + "…"


def tool_public_progress(call: Any) -> list[dict[str, Any]]:
    """Project explicit public tool facts, never agent prose or hidden reasoning.

    Unknown tool schemas stay silent unless they opt into public_progress.
    Evidence IDs remain sidecar provenance, not user-facing jargon.
    """
    state = getattr(getattr(call, "state", None), "value", "")
    metadata = getattr(call, "metadata", {}) or {}
    if (state != "completed" or getattr(call, "error", None)
            or not isinstance(metadata, dict) or metadata.get("ok") is not True):
        return []
    return public_updates(metadata.get("public_progress"), call_id=str(getattr(call, "call_id", "")))


def public_updates(value, *, call_id=""):
    """Only explicit bounded facts, with status and provenance, enter public progress."""
    updates = []
    for public in (value[:8] if isinstance(value, list) else [value]):
        if not isinstance(public, dict):
            continue
        kind = public.get("epistemic_status")
        refs = public.get("source_refs")
        finding = commentary_text(public.get("finding"), limit=240)
        if (kind not in ("reported", "hypothesis", "unknown") or not finding
                or not isinstance(refs, list) or not refs or len(refs) > 128):
            continue
        refs = [call_id if ref == "$call" else ref for ref in refs]
        if not all(isinstance(ref, str) and 0 < len(ref) < 200 and public_text(ref, limit=200) for ref in refs):
            continue
        parts = [finding, commentary_text(public.get("meaning"), limit=120),
                 commentary_text(public.get("next_action"), limit=120)]
        text = " ".join(part for part in parts if part)
        if kind == "hypothesis":
            text = "暂定判断（尚未验证）：" + text
        elif kind == "unknown":
            text = "尚未确认：" + text
        updates.append({"topic": "public:" + finding, "text": text, "source_refs": refs[:8], "epistemic_status": kind})
    return updates
