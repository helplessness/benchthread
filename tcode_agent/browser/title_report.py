"""Render only a closed, title-only request from verified browser receipts.

The planner may propose this projection. It may not supply a title, an answer,
an element reference, or an assertion that the job succeeded.
"""
from __future__ import annotations

import json
import re
from urllib.parse import urlsplit

from .program import public_entry
from .trail import verified_returns
from .sequence import CONDITIONAL, HISTORY, SCROLL, UNSAFE, history_direction, parse_plan, search_pair, signed_pixels, unsupported_request

_REQUEST = re.compile(r"(?:告诉我|请?回答|请?返回|请?报告|给出|列出|显示|反馈)(?![的，,])([^。！？!?\n]{1,80})(?=[。！？!?\n]|$)")
_TITLE = re.compile(r"(?:(?:[一二两三四五六七八九十0-9]+个?)|请|按|依次|顺序|实际|到达|访问|打开|"
                    r"点击|点|了|跳转|进入|最后|末次|当前|最终|各|相应|对应|名字|名称|哪个|哪些|分别|"
                    r"从|结果|中|的|到|文档|模块|目录|正文|文章|条目|链接|按钮|页面|网页|发布页|详情页|"
                    r"页|章节|小节|主|副|标题|中文|英文|原文|和|及|与|、|\s)+")
_EXTRA = re.compile(
    r"截图|截屏|识图|视觉|另存|导出|提取|比较|对比|分析|解释|翻译|原因|为什么|总结|概括|摘要|"
    r"复制|粘贴|邮件|分享|作者|发布日期|版本号是多少|刷新|新建|新标签|第[一二三四五六七八九十\d]+[个条项]|"
    r"另外|顺便|同时|还(?:要|需|得|请)|字数|统计|计算|记录|保存|摘录|阅读|写出|附上|提供|确认|检查|核对|验证|"
    r"只(?:返回|输出|回复|给出|回答|要)|格式|表格|仅(?:输出|回复|给出|回答|返回)|换行|JSON|CSV|Markdown|"
    r"\b(?:screenshot|summari[sz]e|compare|extract|explain|quote|translate|format)\b", re.I)
# Only execution constraints already enforced by this route may follow the
# answer request. Unknown clauses (including extra questions) need the planner.
_CONSTRAINT = re.compile(
    r"(?:请)?(?:在|用|使用)?(?:BenchThread|TCode)?(?:内置|隔离)?浏览器(?:的?同一(?:个)?(?:会话|标签页))?"
    r"(?:按顺序|依次)?(?:实际|真实)?(?:操作|执行|浏览)?"
    r"|(?:只|仅)(?:能|可)?(?:在)?(?:开始|最初|首次)(?:时)?打开(?:给出|指定|提供)?的?(?:首页|网址|页面|链接)"
    r"|(?:后续|之后)?(?:仅|只)?(?:通过|使用|用)(?:页面|网页)(?:控件|链接)(?:操作|完成|导航)?"
    r"|(?:不得|禁止|不要|不|勿)(?:拼(?:接)?网址|跳过(?:操作|步骤)|登录|下载|编辑|提交(?:其他内容)?|"
    r"操作鼠标|使用鼠标|移动鼠标|抢鼠标)(?:(?:或|和|、)(?:拼(?:接)?网址|跳过(?:操作|步骤)|登录|下载|编辑|提交(?:其他内容)?))*"
    r"|(?:只|仅)(?:允许)?(?:搜索和浏览|浏览|搜索|查看)"
    r"|(?:请)?(?:只|仅)?(?:根据|依据)(?:已核实的)?(?:证据|实际结果|页面内容)(?:简短|简洁)?(?:回答|回复)"
    r"|(?:若|如)(?:未能|不能|无法)(?:完成|核实)(?:则|就|请)?如实(?:说明|告知)", re.I)


def _title_request(task):
    if CONDITIONAL.search(task) or unsupported_request(task) or _EXTRA.search(task):
        return None
    if re.search(r"前进|后退|\bgo (?:back|forward)\b", HISTORY.sub("", task), re.I):
        return None
    requests = list(_REQUEST.finditer(task))
    if len(requests) != 1:
        return None
    answer = requests[0][1]
    if "标题" not in answer or not _TITLE.fullmatch(answer):
        return None
    before = task[:requests[0].start()]
    # Do not silently omit further work, advice, conditions, or extra questions.
    tail = re.sub(r"\s+", "", task[requests[0].end():])
    if any(part and not _CONSTRAINT.fullmatch(part) for part in re.split(r"[，,。.!！?？；;]+", tail)):
        return None
    return before, answer


def direct_title_task(task):
    """Route an explicit, self-contained browser task. This authorizes no action."""
    match = re.match(r"^(?:请)?(?:打开|访问)\s*(https://[^\s，。；,;]+)[\s，。；,;]+", task, re.I)
    if (not match or not public_entry(match[1]) or len(re.findall(r"https?://", task, re.I)) != 1
            or not (request := _title_request(task))):
        return False
    actions = request[0][match.end():]
    if (UNSAFE.search(actions.replace("发布页", "")) or re.search(
            r"不要|暂停|之前|等我|先问|别点|必须先|请勿|禁止|不许|事先|不用|账户|账号|注册|输入框|表单|"
            r"文件|本地|编写|代码|终端|脚本|另一个|之前的|上次|上文|刚才|继续|先前|同意|批准|授权|"
            r"\b(?:before|stop|hold|wait|avoid|without|never|don't|not)\b", actions, re.I)):
        return False
    return bool(re.search(r"搜索框|检索框|(?:搜索|检索)\s*[“「\"]|点击链接\s*[“「\"]|点击\s*[“「\"][^”」\"\n]{1,150}[”」\"]\s*链接", actions)
                and "点击" in actions and "链接" in actions)


def literal_title_plan(task):
    """A closed list of named links, search pairs, distances and single-entry moves.

    Every clause must match. An extra qualifier, an unknown form, a condition
    or a missing title request leaves the entire plan to normal planning.
    """
    request = _title_request(task)
    if not request or not direct_title_task(task):
        return []
    actions = re.sub(r"^(?:请)?(?:打开|访问)\s*https://[^\s，。；,;]+[\s，。；,;]+", "", request[0], flags=re.I)
    rows, headings, buttons = [], {}, {}
    parts = iter(re.split(r"[，。；、,;\n]+", actions.strip(" ，。；、,;\n")))
    for part in parts:
        part = re.sub(r"^(?:先|再|然后|依次|接着|随后|最后)\s*", "", part.strip())
        if re.match(r"^(?:在)?(?:页首|顶部)?\s*(?:quick search\s*)?(?:搜索框|检索框)", part, re.I):
            pair = search_pair(part + "，" + next(parts, "").strip())
            # A multi-word input needs explicit quote boundaries to take
            # the entire task off the planner, including later navigation.
            if (not pair or pair[2] or UNSAFE.search(pair[0]) or
                    (" " in pair[0] and not part.endswith(('”', '"')))):
                return []
            buttons[len(rows)] = pair[1]
            rows.append({"search": pair[0]})
        elif scroll := SCROLL.fullmatch(part):
            rows.append({"scroll": signed_pixels(scroll)})
        elif link := re.fullmatch(r'点击\s*(链接)?\s*[“「"]([^”」"\n]{1,150})[”」"]\s*(链接)?', part):
            if bool(link[1]) == bool(link[3]) or UNSAFE.search(link[2]):
                return []
            rows.append({"link": link[2]})
        elif move := HISTORY.fullmatch(part):
            rows.append({"history": history_direction(move)})
        elif dest := re.fullmatch(r"后退(?:一次|一页)?回到\s*([\w .()+/-]{1,100}?)\s*(?:文档|页面)", part):
            headings[len(rows)] = dest[1].strip()
            rows.append({"history": "back"})
        else:
            return []
    validated = parse_plan("\n".join(json.dumps(row, ensure_ascii=False) for row in rows), task)
    if validated != rows or not accepts_title_report(task, rows):
        return []
    for i, heading in headings.items():
        rows[i]["return_heading"] = heading
    for i, button in buttons.items():
        rows[i]["button"] = button
    return rows


def accepts_title_report(task, plan):
    if not plan or not (request := _title_request(task)):
        return False
    before, answer = request
    if any(not set(row) & {"search", "link", "scroll", "history"} for row in plan):
        return False
    if [history_direction(m) for m in HISTORY.finditer(before)] != [r["history"] for r in plan if "history" in r]:
        return False
    if [signed_pixels(m) for m in SCROLL.finditer(task)] != [row["scroll"] for row in plan if "scroll" in row]:
        return False
    searches = re.findall(r'输入|键入|(?:搜索|检索|查询)\s*(?=[“「"])', before)
    if len(searches) != sum("search" in row for row in plan):
        return False
    # An implicit submit in “搜索” cannot absorb a missing link click.
    submit = r'(?:点(?:击)?|按下)\s*[“「"]?(?:普通)?(?:搜索|检索|搜尋|go\b|search\b)(?:按钮)?[”」"]?(?=[\s。；;，,]|$)'
    clicks = len(re.findall(r"点击|(?<![网节站])点(?=\s|[“「A-Za-z])", re.sub(submit, "", before, flags=re.I)))
    links = sum("link" in row for row in plan)
    if not links or clicks != links:
        return False
    numbers = re.findall(r"([一二两三四五六七八九十\d]+)个", answer)
    for n in numbers:
        if (int(n) if n.isdecimal() else {"两":2, **dict(zip("一二三四五六七八九十", range(1, 11)))}.get(n)) != links:
            return False
    return True


def _plain(text):
    if (not isinstance(text, str) or len(text) > 180 or not text.isprintable()
            or re.search(r"[<>\\\[\]\x60]|https?://|[\u202a-\u202e\u2066-\u2069]", text, re.I)):
        return ""
    return text.strip()


def render_titles(task, plan, receipts):
    if not accepts_title_report(task, plan):
        return ""
    rows = list(receipts)
    if not rows or rows[0]["action"] != "open" or not task.lstrip().startswith(("打开", "访问", "请打开", "请访问")):
        return ""
    lines = []
    i = 1
    for step in plan:
        if i >= len(rows):
            return ""
        prev, row = rows[i-1], rows[i]
        if "search" in step:
            if row["action"] != "fill" or row.get("input") != step["search"] or not row.get("value_matched"):
                return ""
            i += 1
            if i >= len(rows):
                return ""
            submit = rows[i]
            if "button" in step and _plain(submit.get("control")).casefold() != step["button"]:
                return ""
            if (not submit.get("url_changed") or (submit["action"], submit.get("kind")) != (
                    ("press", "search") if step.get("enter") else ("click", "submit"))):
                return ""
        elif "history" in step:
            if row["action"] != step["history"] or row.get("history_matched") is not True:
                return ""
        elif "scroll" in step:
            result = row.get("scroll") or {}
            if row["action"] != "scroll" or result.get("matched") is not True or result.get("requested") != step["scroll"]:
                return ""
        elif "link" in step:
            label = _plain(row.get("control"))
            if (row["action"] != "click" or row.get("kind") != "a" or not row.get("url_changed")
                    or not label or label.casefold() != step["link"].casefold()):
                return ""
            url = urlsplit(row["url"])
            fragment = url.fragment and url._replace(fragment="") == urlsplit(prev["url"])._replace(fragment="")
            if fragment:
                anchor = row.get("anchor") or {}
                heading = _plain(anchor.get("heading"))
                if not heading or not anchor.get("in_view"):
                    return ""
                lines.append(f"跳转到小节「{heading}」。")
            else:
                title, heading = _plain(row.get("title")), _plain(row.get("h1"))
                if not title or not heading:
                    return ""
                line = f"点击「{label}」后，页面标题为「{title}」。"
                if heading != title:
                    line += f"正文标题为「{heading}」。"
                lines.append(line)
        else:
            return ""
        i += 1
    if i != len(rows) or not lines or not verified_returns(rows):
        return ""
    if any("history" in step for step in plan):
        answer = _title_request(task)[1]
        if re.fullmatch(r"(?:当前|最后|最终)?的?(?:网页|页面|文档)?的?标题", answer):
            title = _plain(rows[-1].get("title"))
            return f"当前页面标题为「{title}」。" if title else ""
        if not re.search(r"点击|依次|按顺序|分别", answer):
            return ""
    if re.search(r"小节|章节", task) and not any(line.startswith("跳转到小节") for line in lines):
        return ""
    return "\n".join(f"{pos}. {value}" for pos, value in enumerate(lines, 1)) if len(lines) > 1 else lines[0]
