"""Keep full versioned references in receipts; use short handles only with the model."""
from copy import copy
import hashlib
import json
import re

from ..message_context import is_real_user_message

_CITATION = re.compile(r'\[knowledge:([A-Za-z0-9_-]{1,2400})\]')
_MARKER = re.compile(r'\[knowledge:(?:([A-Za-z0-9_.:-]{1,2400})\]|([A-Za-z0-9_-]{1,2400})(?=$|[\s。，,.;；:：!?！？)*]))')
_CODE = re.compile(r'(```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`\n]*`)')
_INLINE_MARKERS = re.compile(r'`\s*(?:\[knowledge:[A-Za-z0-9_-]{1,2400}\]\s*)+`')
_SHORT = re.compile(r'K[0-9a-f]{10}')


def _handle(reference):
    return "K" + hashlib.sha256(reference.encode()).hexdigest()[:10]


def _references(data, action):
    """Only the reader's own top-level fields, never text inside a paper."""
    if not isinstance(data, dict):
        return
    if action == "search" and isinstance(data.get("候选资料"), list):
        for item in data["候选资料"]:
            if isinstance(item, dict) and isinstance(item.get("来源读取参数"), str) and item["来源读取参数"]:
                yield item, "来源读取参数", item["来源读取参数"]
    elif action == "read" and data.get("核对情况") == "已读取当前保存来源":
        linked = data.get("关联依据")
        for item in [data, *(linked if isinstance(linked, list) else [])]:
            if isinstance(item, dict) and (match := _CITATION.fullmatch(str(item.get("引用") or ""))):
                yield item, "引用", match[1]


def knowledge_prompt(content, action):
    """Project a copy before prompt truncation. Don't mutate the durable tool result."""
    try:
        data = json.loads(content)
    except (TypeError, ValueError):
        return content
    for item, key, reference in _references(data, action):
        short = _handle(reference)
        item[key] = short if action == "search" else f"[knowledge:{short}]"
    return json.dumps(data, ensure_ascii=False)


def _issued(messages, actions):
    for message in reversed(messages or []):
        if is_real_user_message(message):
            break
        if message.role != 'tool':
            continue
        for call in message.tool_calls or []:
            if call.tool_name != 'knowledge_search' or call.error or not isinstance(call.arguments, dict):
                continue
            action = call.arguments.get("action", "search")
            state = getattr(call, "state", None)
            if not isinstance(action, str) or action not in actions or getattr(state, "value", state) != "completed":
                continue
            try:
                data = json.loads(call.output)
            except (ValueError, TypeError):
                continue
            for _, _, reference in _references(data, action):
                yield reference


def resolve_read_handle(handle, messages):
    if not _SHORT.fullmatch(handle):
        return handle  # older clients and transcripts use the full reference
    matches = {ref for ref in _issued(messages, {"search", "read"}) if _handle(ref) == handle}
    if len(matches) != 1:
        raise ValueError("来源编号不属于当前检索，请重新搜索后再读取")
    return matches.pop()


def repair_knowledge_delimiters(text, messages, *, require_read=False, handles_only=False):
    if '[knowledge:' not in text:
        return text, 0
    issued = set(_issued(messages, {"read"}))
    lookup = {}
    for ref in issued:
        lookup.setdefault(_handle(ref), set()).add(ref)
    repairs = 0

    def replace(match):
        nonlocal repairs
        key = match[1] or match[2]
        if handles_only and not _SHORT.fullmatch(key):
            return match[0]
        refs = lookup.get(key, ())
        if len(refs) == 1:
            key = next(iter(refs))
        elif key not in issued:
            # Never guess a similar ID or replace an older version with a new one.
            if not require_read:
                return match[0]
            repairs += 1
            return "（来源未核对）"
        elif match[1]:
            return match[0]
        repairs += 1
        return f"[knowledge:{key}]"

    chunks = _CODE.split(text)
    for index, chunk in enumerate(chunks):
        if index % 2:
            # Some models style the entire citation as inline code. Only unwrap
            # standalone markers in answers, never a code example or a file edit.
            if not require_read or not _INLINE_MARKERS.fullmatch(chunk):
                continue
            keys = _CITATION.findall(chunk)
            if not all(_SHORT.fullmatch(key) or (not handles_only and key in issued) for key in keys):
                continue
            chunk = chunk[1:-1].strip()
        chunks[index] = _MARKER.sub(replace, chunk)
    return ''.join(chunks), repairs


def project_knowledge_citations(messages):
    """Project public research replies without rewriting the saved transcript."""
    from .routing import ResearchRouteEnvelopeParser
    receipts = []
    for message in messages:
        if is_real_user_message(message):
            receipts.clear()
        elif getattr(message, "role", None) == "tool":
            receipts.append(message)
        elif getattr(message, "role", None) == "assistant" and isinstance(message.content, str):
            content = ResearchRouteEnvelopeParser.visible_reply(message.content)
            if "[knowledge:K" in content:
                content, _ = repair_knowledge_delimiters(
                    content, receipts, require_read=True, handles_only=True,
                )
            if content != message.content:
                message = copy(message)
                message.content = content
        yield message
