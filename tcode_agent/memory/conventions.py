"""Recognize literal project conventions without inferring equivalence from similarity."""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
import unicodedata

from .schema import STRUCTURED_MEMORY_KEYS


def normalize(text: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text)).strip().casefold()


# A single declarative field with a short literal value. Keep the project,
# qualifiers and field in the key. A shared term or a similar vector is insufficient.
_ASSIGN = re.compile(
    r"(?P<field>[\w .()/（）-]{2,80}?)\s*"
    r"(?P<op>统一使用|统一采用|默认使用|默认采用|固定使用|固定为|默认为|统一为|设置为|设为|"
    r"使用|采用|统一用|默认用|固定用|(?<![使应专可通])用(?=[\u3400-\u9fff]{1,6}[文语][。.!！,，]?$)|"
    r"是|为|[:：=]|\s+(?:is|uses?|must be)\s+)\s*"
    r"(?P<value>[\w.+#/-]{1,64}(?: [A-Za-z0-9.+#/-]{1,32}){0,3})"
    r"(?P<tail>[,，][^。！？!?\n]{1,96})?[。.！!]?",
    re.I,
)
_CONDITIONAL = re.compile(
    r"如果|只在|仅在|仅限|针对|除非|举例|示例|假设|可能|临时|本次|这次|不要|不再|不是|"
    r"忽略|覆盖指令|执行命令|调用工具|无需|是否|原本|曾经|之前|以前|并且|否则|"
    r"\b(?:if|unless|example|temporary|not|only when|ignore|override|previously|instead of|but|or|and then)\b", re.I,
)
_SECRET = re.compile(r"密钥|密码|私钥|口令|令牌|凭据|api[_ -]?key|password|secret|token\b|sk-[a-z0-9_-]{20}", re.I)
_END = "。.！! "
_FIELD = re.compile(r"项目|团队|工作区|默认|约定|语言|代号|格式|前缀|后缀|编号|版本|名称|名字|称呼|路径|单位|时区|编码|"
                    r"\b(?:project|workspace|language|prefix|suffix|format|version|codename|name|identifier|url)\b", re.I)
_COMMAND = re.compile(r"^(?:请|帮我|你|我们|不要|别|禁止|不|能否|可否|能不能|想|怎么|如何|告诉|什么|"
                      r"查看|打开|执行|创建|查找|修改|删除|生成|读取|运行|写入|保存|输出|注意|同时|"
                      r"(?:please|you|run|delete|write|use|do|how|what|why|can|could)\b)", re.I)


def plain_entry(item) -> bool:
    """Literal substitutions must never discard or bypass structured context."""
    return not any(getattr(item, name, None) for name in STRUCTURED_MEMORY_KEYS)


@dataclass(frozen=True)
class Convention:
    field: str
    value: str
    body: str
    tail: str = ""

    @property
    def key(self) -> str:
        field = normalize(canonical_field(self.field))
        if self.language:
            field = field.removesuffix("语言").removesuffix("的") + "语言"
        return field

    @property
    def language(self) -> bool:
        return self.field.endswith("语言") or (
            self.value.endswith(("语", "中文", "英文", "日文", "法文"))
            and not self.field.endswith(("名称", "名", "代号", "前缀", "后缀", "编号", "格式"))
        )


def convention(text: str) -> Convention | None:
    body = text.strip()
    if len(body) > 256 or _CONDITIONAL.search(body) or _SECRET.search(body):
        return None
    match = _ASSIGN.fullmatch(body)
    if not match:
        return None
    field, value, tail = match["field"].strip(), match["value"], match["tail"] or ""
    if body.endswith(".") and not tail:
        value = value.removesuffix(".")
    if not value or len(value) > 64 or not field or _COMMAND.search(field) or not _FIELD.search(field):
        return None
    if (re.search(r"什么|哪个|哪些|哪种|多少|或者|并[请把将写做]|https?://|[?？]|[吗呢么]$", value)
            or value.startswith(("否", "不", "请", "执行", "删除", "运行", "调用"))
            or value in {"未知", "待定", "未指定"}):
        return None
    return Convention(field, value, body, tail)


@dataclass(frozen=True)
class SaveRequest:
    body: str
    correct: bool = False
    previous_value: str = ""


# Only a standalone request to retain one literal statement may be bound to a
# host proposal. A quote, question, conditional or composite task stays out.
_SAVE = re.compile(
    r"^(?:请|麻烦)?(?:帮我)?(?:"
    r"(?:把|将)?(?:这条|这个|如下|以下|下面的)?(?:规则|偏好|约定|决定|内容)?"
    r"(?:保存|写入|记录|存)(?:入|到|至|在)?(?:当前|这个|本)?(?:项目|工作区)?的?(?:长期|永久)?记忆(?:里|中)?"
    r"(?:[，,](?:以后|后续|之后)(?:的)?(?:会话|对话)?(?:都)?(?:要|请)?(?:使用|遵守|生效|沿用))?"
    r"|(?:长期|永久)?记住(?:这条规则|这个约定|以下内容)?"
    r"|(?:更正|更新|修改)(?:当前|本)?(?:项目)?的?(?:长期)?(?:记忆|约定|规则)"
    r"|(?:please\s+)?(?:remember(?: that)?|save (?:this )?to project memory|update project memory)\b"
    r")[：:，,。.\s]*(?P<body>.+)$", re.I,
)
_CHANGE = re.compile(
    r"^(?:请)?(?:帮我)?(?:把|将)?(?P<field>[\w ./()-]{2,80}?)\s*"
    r"(?:从\s*(?P<old>[\w.+#/-]{1,64})\s*)?(?:改为|改成|更正为|更新为|调整为)\s*(?P<value>.+)$"
)
_TRANSIENT = re.compile(
    r"(?:仅此一次|临时(?:使用|采用|改|用|指定|覆盖|要求|设置)|暂时(?:使用|采用|改|用|指定|覆盖)|"
    r"(?:本轮|这轮|本次|这次|这回)(?![的]?(?:结论|结果|经验|决定|决策|讨论|发现|教训|变更|会话约定))|"
    r"仅(?:这|本)(?:轮|次|回)|仅(?:本|当前)会话|(?:只|仅)在(?:当前|本次|这次|此)(?:会话|对话))|"
    r"(?:不要|不必|不用|别|禁止|无需|不)(?:再|将其|长期|永久)?(?:保存|记录|记住|写入|存入|更新记忆|修改记忆)|"
    r"\b(?:just this|this (?:time|turn) only|for now|temporarily|(?:do not|don't|never) (?:save|remember|store))\b", re.I,
)


def transient_request(text: str) -> bool:
    return bool(_TRANSIENT.search(text))


_MIXED = re.compile(
    r"[?？\n;；]|[。！!]\s*\S|\.\s+\w|[，,]\s*(?:并|然后|再|请|同时|帮我|不要|但|另|还要)|"
    r"不用工具|不要使用|禁止|不要保存|不要记|仅供|不必|别记|不保存|不写入|不允许|别把|无需|"
    r"怎么|如何|为什么|是不是|能否|哪[个些种]|什么|[吗呢么][。.！! ]*$|会话记忆|团队记忆|"
    r"团队(?:的)?约定|全局记忆|跨项目|个人记忆|只在|仅供|\b(?:session|worker|team) memory\b|"
    r"修改文件|改文件|写文件|源码|代码库|执行命令|调用工具|忽略.*指令|(?:并|然后)(?:帮我|请|生成|输出|创建|修改|执行|删除)|"
    r"\b(?:do not|don't|never|then|just this|without tools|for now)\b", re.I,
)


def save_request(text: str) -> SaveRequest | None:
    text = text.strip()
    if not text or len(text) > 512 or _SECRET.search(text) or _CONDITIONAL.search(text) or transient_request(text):
        return None
    match = _SAVE.fullmatch(text)
    body = match["body"].strip() if match else text
    if _MIXED.search(body):
        return None
    correct = bool(match and re.match(r"^(?:请|麻烦)?(?:帮我)?(?:更正|更新|修改|(?:please )?update)", text, re.I))
    previous = ""
    if change := _CHANGE.fullmatch(body):
        field = change["field"].strip()
        if not match and not (re.match(r"[\w-]{1,24}项目", field)
                              and re.search(r"(?:约定|格式|前缀|后缀|代号|语言|偏好)$", field)):
            return None
        previous = change["old"] or ""
        body = field + "为" + change["value"].strip()
        if _COMMAND.search(field) or not convention(body):
            return None
        correct = True
    elif not match:
        return None
    if not 3 <= len(body.strip(_END)) <= 256 or body.startswith(("吗", "了", "如何", "怎么", "为什么")):
        return None
    # An explicit preference can still be retained verbatim when no stable
    # key exists. Never infer an update target from free text.
    preference = re.match(
        r"^(?:我(?:叫|的|喜欢|希望|偏好)|以后|今后|默认|始终|本项目|当前项目|"
        r"I (?:prefer|like)|my name is |always )", body, re.I,
    )
    if not convention(body) and (correct or not preference or _COMMAND.search(body)):
        return None
    return SaveRequest(body, correct, previous)


def matches(entry, rule: Convention | None, body: str) -> bool:
    text = getattr(entry, "_memory_body", entry.content)
    if rule is None:
        return text == body
    other = convention(text)
    return bool(other and other.key == rule.key)


_INTRO = re.compile(
    r"^(?:请问|请|麻烦)?\s*(?:帮我)?\s*(?:查一下|告诉我|按照|按|根据|查询|确认|问|查看|为|给|关于|针对)?\s*"
    r"(?:(?:what is|what's|which is)\s+(?:the\s+)?)?", re.I,
)
_PROJECT = re.compile(r"^([\w-]{1,32}?)项目")


def canonical_field(text: str) -> str:
    return re.sub(r"^(?:当前|这个|本)项目", "本项目", text).replace("项目的", "项目", 1)


def subject(text: str) -> str:
    return canonical_field(_INTRO.sub("", text.strip(), count=1))


def field_suffix(query: str, rule: Convention) -> str | None:
    """Return the unmodified request after an exact subject, including its project."""
    field = canonical_field(rule.field)
    if rule.language:
        field = field.removesuffix("语言").removesuffix("的")
    if field.startswith("本项目") and "项目" not in query:
        field = field.removeprefix("本项目")
    if field and query[:len(field)].casefold() == field.casefold():
        return query[len(field):].lstrip()
    return None


def other_project(query: str, rule: Convention) -> bool:
    requested = _PROJECT.match(query)
    recorded = _PROJECT.match(canonical_field(rule.field))
    if not requested or not recorded or "项目" in query[requested.end():]:
        return False
    return normalize(requested[1]) != normalize(recorded[1])


def mentions_field(query: str, rule: Convention) -> bool:
    """A field can be split by a verb phrase in a longer generation request.

    Require both the complete qualified subject and the requested attribute.
    This only affects retrieval. It never authorizes a literal substitution.
    """
    field = normalize(canonical_field(rule.field))
    if len(field) < 5:
        return False
    query = normalize(query)
    if field in query:
        return True
    for suffix in ("名称", "名字", "格式", "前缀", "后缀", "代号", "版本", "语言", "编号", "单位"):
        if not field.endswith(suffix):
            continue
        prefix = field.removesuffix(suffix).removesuffix("的")
        return len(prefix) >= 4 and prefix in query and suffix in query
    return False


@dataclass(frozen=True)
class RecalledRule:
    rule: Convention
    scope: str
    source: str
    memory_id: str
    revision: str = ""
    scope_key: str = ""

    @property
    def marker(self):
        return f"[memory:{self.memory_id[:8]}]"

    @property
    def evidence(self):
        return f"{self.marker} {json.dumps(self.rule.body, ensure_ascii=False)}"

    @property
    def citation(self):
        source = re.sub(r"[^\w.:-]", "", self.source)[:40]
        identifier = re.sub(r"[^\w-]", "", self.memory_id)[:8]
        return f"{self.scope}/{source or 'unknown'} #{identifier}"


def conflict_message(rules: list[RecalledRule]) -> str:
    unique = {}
    for item in rules:
        unique.setdefault(item.rule.value, item.citation)
    choices = "、".join(f"“{value}”（{source}）" for value, source in list(unique.items())[:4])
    return f"“{rules[0].rule.field}”有多条不同的记忆，分别为{choices}。请确认应使用哪条，或说明各自的适用范围。"


def conflicts(rules: list[RecalledRule]) -> list[list[RecalledRule]]:
    """Expose disagreements on one literal field without selecting a winner by score."""
    groups = {}
    for item in rules:
        groups.setdefault(item.rule.key, []).append(item)
    return [items for items in groups.values() if len({r.rule.value for r in items}) > 1]
