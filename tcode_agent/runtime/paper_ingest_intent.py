"""Turn-scoped confirmation for the Paper Library."""

import re

SAVE = "保存到本地文献库"
SKIP = "不保存，只临时分析"

HARD_SKIP_PATTERNS = (
    "不要入库", "不入库", "无需入库", "不需要入库", "别入库", "不必入库",
    "不要保存", "不保存", "别保存", "无需保存", "不需要保存", "不必保存",
    "不要存", "不存", "别存",
    "不希望保存", "不想保存",
    "don't save", "do not save", "no save", "skip ingest", "without ingest",
)
SOFT_SKIP_PATTERNS = (
    "只分析", "临时分析", "只是分析", "仅分析", "只做分析", "临时看一下",
    "just analyze", "only analyze",
)
# Public compatibility surface: this remains the combined skip vocabulary.
SKIP_PATTERNS = HARD_SKIP_PATTERNS + SOFT_SKIP_PATTERNS

_SAVE_PATTERNS = (
    "force_reindex", "force reindex", "重新入库", "强制入库", "请入库", "帮我入库",
    "直接入库", "并入库", "先入库", "写入库", "存入库", "加入库", "已确认保存",
    SAVE, "保存进本地文献库", "保存到本地数据库", "保存进本地数据库", "保存到本地库",
    "保存进本地库", "重建索引", "重新索引", "add to library",
    "save to local database", "save into local database", "save to local library",
)
_LIBRARY_TARGET = r"(?:收录|添加|加入|存入|保存)(?:到|至|进)?(?:当前工作区|本地|当前)?的?文献库"
_LIBRARY_REQUEST = re.compile(
    rf"(?:^|[。；;，,\n])\s*(?:(?:请\s*)?(?:帮我\s*)?(?:把|将)[^。；;，,\n]{{1,96}}?"
    rf"|请(?:帮我)?|帮我)(?:直接|先)?{_LIBRARY_TARGET}"
    r"(?=$|[\s。；;，,！!]|并|后|再)"
)
_NEGATED_SAVE = re.compile(
    rf"(?:不要|不|别|无需|不需要|不必)(?:[^。；;\n]{{0,3}}(?:入库|保存|ingest)"
    rf"|[^。；;，,\n]{{0,60}}{_LIBRARY_TARGET})",
    re.IGNORECASE,
)
_SAVE_OBJECT = re.compile(
    r"(?:入库|保存|存入|存到|放进|写入)\s*(?:这|该|此|那|本)?\s*(?:篇|份|个)?\s*"
    r"(?:pdf|论文|文献|paper|article)",
    re.IGNORECASE,
)
_SAVE_REQUEST = re.compile(
    r"(?:请|帮我|把|将|需要)[^\n。；;]{0,45}入库(?:\b|到|至)|^\s*(?:please\s+)?ingest\b",
    re.IGNORECASE,
)
_QUESTION = re.compile(
    r"(?:是否|要不要|能否判断).{0,15}(?:入库|保存)|(?:入库|保存).{0,3}[吗？?]"
    rf"|(?:是否|能否|如何|怎么|检查|查询|已|如果|能不能|可以|考虑|解释|翻译|举例|改写)[^。；;\n]{{0,96}}{_LIBRARY_TARGET}"
    rf"|{_LIBRARY_TARGET}[^。；;\n]{{0,20}}[吗？?]",
    re.IGNORECASE,
)
_SAVE_HINT = re.compile(r"入库|保存|ingest|add to library", re.IGNORECASE)


def _has_save_intent(text):
    value = str(text or "").strip()
    return bool(
        value
        and (
            any(pattern in value for pattern in _SAVE_PATTERNS)
            or (_LIBRARY_REQUEST.search(value) and not _QUESTION.search(value))
            or _SAVE_OBJECT.search(value)
            or _SAVE_REQUEST.search(value)
            or re.fullmatch(r"(?:入库|保存|ingest)[。.!！ ]*", value, re.IGNORECASE)
        )
    )


def _refuses_save(text):
    # A missing file is not a refusal to store it.
    text = text.replace("不存在", "")
    return bool(_NEGATED_SAVE.search(text)) or any(
        pattern in text for pattern in HARD_SKIP_PATTERNS
    )


def answer_allows_save(value):
    text = str(value or "").strip().lower()
    if not text:
        return False
    if text in {"1", "yes", "y", "true", "ok", "确认", "是", "保存", "入库"}:
        return True
    if text in {"2", "no", "n", "false", "取消", "否", "不", "不保存", "跳过", "skip"}:
        return False
    if _refuses_save(text):
        return False
    return _has_save_intent(text)


def current_paper_ingest_intent(messages, *, trust_request=True):
    messages = list(messages or [])
    current = next((i for i in range(len(messages) - 1, -1, -1)
                    if getattr(messages[i], "role", "") == "user"), -1)
    text = str(getattr(messages[current], "content", "") or "").lower() if current >= 0 else ""
    # Duplicate prevention is not a refusal to ingest a missing document.
    # It is not authorization either: require a separate explicit save request.
    text = re.sub(r"(?:不要|无需|不必|别)重复(?:入库|保存)", "", text)
    save_intent = _has_save_intent(text)
    if trust_request:
        hard_skip = _refuses_save(text)
        soft_skip = any(pattern in text for pattern in SOFT_SKIP_PATTERNS)
        if hard_skip:
            return "skip"
        if soft_skip:
            return "ask" if save_intent or _SAVE_HINT.search(text) else "skip"
    for message in reversed(messages[current + 1:]):
        for call in getattr(message, "tool_calls", []) or []:
            if (call.tool_name == "question" and not call.metadata.get("skipped")
                and not call.metadata.get("auto_confirmed") and call.arguments.get("options") == [SAVE, SKIP]):
                answer = call.metadata.get("answer")
                if answer:
                    return "save" if answer_allows_save(answer) else "skip"
    if not trust_request or _QUESTION.search(text):
        return "ask"
    if save_intent:
        return "save"
    return "ask"


__all__ = [
    "HARD_SKIP_PATTERNS",
    "SAVE",
    "SKIP",
    "SKIP_PATTERNS",
    "SOFT_SKIP_PATTERNS",
    "answer_allows_save",
    "current_paper_ingest_intent",
]
