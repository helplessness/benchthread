"""Typed, turn-local data edges for the background navigation planner.

Only a direct user clause can create an edge. Model output never supplies a
field, selector, transform or destination. A result is a scalar, never code.
"""
from __future__ import annotations

from dataclasses import dataclass
import re

from ..browser.sequence import CONDITIONAL, UNSAFE, unsupported_request
from ..prompt.security import scan_prompt_text

FIELDS = {
    "title": ("网页标题", "页面标题", "标题"),
    "h1": ("页面主标题", "网页主标题", "主标题", "H1"),
    "page": ("页码",),
    "pages": ("总页数", "页数"),
    "tab": ("工作表名称", "工作表名", "标签名称", "标签名", "工作表", "标签页"),
    "tabs": ("工作表总数", "工作表数量", "标签页数量", "标签总数"),
}
PRODUCES = {"web": ("title", "h1"), "page": ("page", "pages"), "tab": ("tab", "tabs")}
_NAMES = {name.casefold(): key for key, names in FIELDS.items() for name in names}
_FIELD = "(?:" + "|".join(sorted(_NAMES, key=len, reverse=True)) + ")"
_N = r"第\s*[一二三四1234]\s*"
_SOURCE = (rf"(?:{_N}(?:个网页|个页面|张网页|路|项|个任务)|上一(?:项|路|个网页)|"
           r"Numbers|预览程序|预览|Preview)")
_TERM = rf"{_SOURCE}\s*(?:中|里)?\s*的?\s*(?:最终|当前|最后)?(?:选中|选择)?的?\s*{_FIELD}"
_TAB = r"(?:切换到|切换至|切到|切至|切回|选择)"
_LINK = r"(?:点开|点击|点进)"
_SEARCH = r"(?:搜索|检索|搜一下)"
_PAGE = r"(?:跳到|翻到|翻至|转到|定位到)"
_BY = r"(?:按照|按|使用|用|根据|依据)"
_SAME = r"(?:同名|相同|一致|对应)(?:的)?"
TRANSFER = (
    rf"(?:{_TAB}\s*(?:工作表|标签页)?(?:与|和)?\s*{_TERM}(?:\s*{_SAME}(?:工作表|标签页))?"
    rf"|{_PAGE}\s*(?:与|和)?\s*{_TERM}(?:\s*{_SAME}(?:页码|页))?"
    rf"|{_LINK}\s*(?:链接)?(?:与|和)?\s*{_TERM}(?:\s*{_SAME}链接)?"
    rf"|{_SEARCH}\s*{_TERM}"
    rf"|{_BY}\s*{_TERM}\s*(?:来)?(?:切换工作表|选择工作表|切换标签页|翻页|跳转|点击同名链接|搜索|检索))"
)
READ = rf"(?:读取|查看|查一下)\s*(?:当前|选中|当前选中)?的?(?:PDF\s*的?)?{_FIELD}"
WAIT = (rf"(?:等到|等待|等|待)\s*{_SOURCE}(?:\s*(?:和|与|、)\s*{_SOURCE}){{0,2}}"
        r"\s*(?:都|均)?(?:核实|核验|执行|处理)?(?:完成|结束)(?:后|之后)?[，,、\s]*(?:再)?")


@dataclass(frozen=True)
class Ref:
    source: str | int
    field: str
    sink: str


def wait_sources(raw):
    return tuple(re.findall(_SOURCE, raw, re.I))


def field_name(raw):
    return _NAMES[re.search(_FIELD, raw, re.I)[0].casefold()]


def transfer(raw):
    source = re.search(_SOURCE, raw, re.I)
    rest = raw[source.end():]
    if re.match(_TAB, raw) or raw.endswith(("切换工作表", "选择工作表", "切换标签页")):
        sink = "tab"
    elif re.match(_PAGE, raw) or raw.endswith(("翻页", "跳转")):
        sink = "page"
    elif re.match(_LINK, raw) or raw.endswith("点击同名链接"):
        sink = "link"
    else:
        sink = "search"
    return Ref(source[0], field_name(rest), sink)


def resolve(selector, current, targets):
    """Resolve a user ordinal or app name to the target atom's ID, not its position."""
    key = re.sub(r"\s", "", selector).casefold()
    if key.startswith(("第", "上")):
        options = [i for i, atom in targets.items() if not key.endswith(("网页", "页面")) or atom.kind == "web"]
        if key.startswith("上"):
            return max((i for i in options if i < current), default=None)
        idx = int(key[1].translate(str.maketrans("一二三四", "1234"))) - 1
        return options[idx] if idx < len(options) else None
    aliases = ({"numbers", "com.apple.iwork.numbers"} if key == "numbers"
               else {"预览", "预览程序", "preview", "com.apple.preview"})
    matches = [i for i, atom in targets.items() if atom.kind == "app" and atom.value.casefold() in aliases]
    return matches[0] if len(matches) == 1 else None


def safe_label(value):
    """Only printable, bounded labels may be used in a navigation step or report."""
    if (type(value) is not str or not re.fullmatch(r"[\w .+()-]{1,100}", value)
            or value != value.strip() or ".." in value or re.search(r"[A-Za-z0-9_-]{32,}", value)
            or UNSAFE.search(value) or CONDITIONAL.search(value) or unsupported_request(value)
            or scan_prompt_text(value, source="tool_result:gui_navigation").blocked):
        return None
    return value


def safe_scalar(ref, value):
    """Reject free-form extraction, command fragments and secrets. Never coerce a bool."""
    if ref.field in {"page", "pages", "tabs"}:
        if type(value) is not int or not 1 <= value <= 40:
            return None
        return value if ref.sink == "page" else str(value)
    if not safe_label(value):
        return None
    if ref.sink == "page":
        m = re.fullmatch(r"(?:第\s*)?([1-9]\d?)\s*页?", value)
        return int(m[1]) if m and int(m[1]) <= 40 else None
    return value
