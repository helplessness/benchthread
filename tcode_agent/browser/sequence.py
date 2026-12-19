"""Bind a short, untrusted proposal to fresh public-browser observations."""
from __future__ import annotations

import json
import re
from urllib.parse import parse_qs, unquote, urlsplit

MAX_LINES = 10
MAX_HISTORY = 4
REF = re.compile(r"r(\d+)-e\d+")
HISTORY = re.compile(
    r"(?:^|[。！？；、，,;!\n])\s*(?:请|先|再|然后|接着|随后|最后|then\b)?\s*"
    r"(?:(?P<cn>后退|前进)(?:一(?:次|页|步)|1次)?(?=[，。；、,;!\s]|回到|后|进入|到|至|$)"
    r"|go\s+(?P<en>back|forward)(?:\s+once)?(?=[,.;!\n]|$))", re.I)
SCROLL = re.compile(
    r"(?:(?:向|往)?(?P<cn>[上下])滚(?:动)?|滚动(?:至|到)?(?P<cn_after>[上下])|"
    r"\bscroll\s+(?P<en>up|down))\s*(?P<pixels>[0-9]{1,5})(?:\s*(?:像素|px|pixels?))?", re.I,
)
NEGATION = re.compile(r"(?:不(?:要|能|得|许|可)?|别|勿|禁止|切勿|不要再|never|don't|do not|avoid)\s*(?:再|去|继续)?"
                      r"(?:点|提交|按|回车|输入|搜索|检索|查询|滚|上滚|下滚|[向往][上下]|前进|后退|go (?:back|forward)|click|enter|press|submit|type|fill|search|scroll)", re.I)
CONDITIONAL = re.compile(r"如果|除非|直至|直到|一旦|一看到|看到.{1,80}(?:就|即)停|\bif\b|\buntil\b|\bonce\b", re.I)
_EXCLUDE_PROMOTIONS = re.compile(
    r"(?:不要|禁止|勿|别)点(?:击)?(?:视频|广告|赞助链接)(?:(?:或|和|、)(?:视频|广告|赞助链接))*(?=[，。；\s]|$)")
_SECRET = re.compile(r"(?i)密码|口令|验证码|信用卡|私钥|api[ _-]?key|password|secret|token=|sk-[a-z0-9_-]{12,}")


def unsupported_request(task):
    # The renderer always excludes recognized videos and promotions from
    # automatic link activation. Other negative instructions need the planner.
    return bool(NEGATION.search(_EXCLUDE_PROMOTIONS.sub("", task)) or _SECRET.search(task))


UNSAFE = re.compile(
    r"(?:/|[?&])(?:login|logout|account|delete|remove|edit|upload|pay|checkout|consent|oauth|admin|auth)(?:[/?&#=]|$)"
    r"|\b(?:password|credit card|sign in|sign out|log in|register|captcha|purchase|payment|unsubscribe|sign up|delete|download)\b"
    r"|密码|验证码|登录|注册|同意协议|付费|购买|付款|删除|发送|发布|上传|下载", re.I,
)


def unique_object(pairs):
    result = dict(pairs)
    if len(pairs) != len(result):
        raise ValueError("duplicate field")
    return result


def history_direction(match):
    return "back" if (match["cn"] or match["en"].lower()) in ("后退", "back") else "forward"


def _possible_history(plan):
    """Never propose navigation before the opening entry or past a branch."""
    current = end = 0
    for item in plan:
        if "history" in item:
            current += -1 if item["history"] == "back" else 1
            if not 0 <= current <= end:
                return False
        elif "search" in item or "link" in item:
            current += 1
            end = current
    return True


def literal_plan(task: str) -> list[dict]:
    """A small, unambiguous command list needs no inference.

    Any extra words (constraints, alternatives, conditions or questions)
    defer to the planner. Never extract a subset of a compound request here.
    """
    body = re.sub(r"^\s*(?:请)?(?:打开|访问|open|visit)\s*https?://[^\s，。；,;]+[\s，。；,;]+", "", task, flags=re.I)
    items = []
    for part in re.split(r"[，。；,;\n]+", body.strip(" .，。；,;\n")):
        part = re.sub(r"^(?:然后|再|接着|随后|then\b)\s*", "", part.strip(), flags=re.I)
        if match := SCROLL.fullmatch(part):
            items.append({"scroll": signed_pixels(match)})
        elif match := HISTORY.fullmatch(part):
            items.append({"history": history_direction(match)})
        elif match := re.fullmatch(r'(搜索|检索|search(?: for)?|点击链接|click link)\s*[“"]([^"”]{1,150})[”"]', part, re.I):
            op = "link" if match[1].casefold() in ("点击链接", "click link") else "search"
            items.append({op: match[2]})
        else:
            return []
    return parse_plan("\n".join(json.dumps(item, ensure_ascii=False) for item in items), task)


def signed_pixels(match):
    direction = match['cn'] or match['cn_after'] or match['en'].casefold()
    return int(match['pixels']) * (-1 if direction in ("上", "up") else 1)


def search_pair(text):
    """Parse one complete query + named submit. No authority to bind a form."""
    start = re.match(
        r"(?P<prefix>[^，。；,;\n]{0,24}?)(?:搜索框|检索框|search box|quick search)\s*(?:中|内)?\s*"
        r"(?:完整)?(?:输入|键入|type|fill)\s*(?:英文\s+)?"
        r'(?:"([^"\n]{1,150})"|“([^”\n]{1,150})”|([a-z0-9_+.-]+(?: [a-z0-9_+.-]+)*))'
        r"\s*[,，]\s*(?:再)?(?:点击|点|click)\s*(?:普通)?(?P<button>搜索|检索|go|search)(?:按钮)?(?:[\s。；;，,]+|$)", text, re.I)
    if (not start or not re.fullmatch(
        r"(?:(?:在|该|主|页|网|面|顶部|页首|上方|中央|中间|左侧|右侧|的|quick search|in the|top|main)\s*)*",
        start["prefix"], re.I)):
        return None
    query = next(s for s in start.groups()[1:4] if s)
    return query, start["button"].casefold(), text[start.end():]


def explicit_search_prefix(task, view):
    """Match a complete literal input and submission independently of a planner."""
    if unsupported_request(task) or CONDITIONAL.search(task):
        return None
    opening = re.match(r"^\s*(?:请)?(?:打开|访问|open|visit)\s*https?://[^\s，。；,;]+[\s，。；,;]+", task, re.I)
    if not opening or not (pair := search_pair(task[opening.end():])):
        return None
    query, requested, rest = pair
    field = one(controls(view, "search"))
    button = field and one([e for e in controls(view, "submit") if e["form"] == field["form"]])
    if not button or field.get("value") or not parse_plan(json.dumps({"search": query}), task):
        return None
    label = (button.get("text") or button.get("value", "")).casefold()
    if requested != label and not ({requested, label} <= {"搜索", "search", "检索", "搜尋"}):
        return None
    return {"search": query}, rest


def _search_requested(prefix, trailing, enter):
    """Naming a search field authorizes filling it, not submitting it."""
    direct = re.search(r'(?:搜索|检索|查询|\bsearch(?:\s+for)?)\s*[“"「]?\s*$', prefix, re.I)
    following = re.sub(
        r'^[”"」]?\s*(?:之后|后)?\s*[,，。；;]?\s*(?:再|然后|接着|并|and\b|then\b)?\s*',
        "", trailing, count=1, flags=re.I)
    if enter:
        return bool(re.match(r'(?:按(?:下)?|press\s+|hit\s+)?(?:回车|回車|enter\b|return\b)', following, re.I))
    return bool(direct or re.match(
        r'(?:提交|进行搜索|(?:点(?:击)?|按下|click\s+)(?:普通|the\s+)?\s*[“"「]?'
        r'(?:搜索|检索|搜尋|go\b|search\b|submit\b)|submit\b)', following, re.I))


def parse_plan(text: str, task: str) -> list[dict]:
    if not isinstance(text, str) or len(text) > 4096:
        return []
    # Commands are proposals, never authority. Reject negated actions and
    # require distances and literal targets in their original order.
    if unsupported_request(task):
        return []
    scrolls = iter(SCROLL.finditer(task))
    moves = list(HISTORY.finditer(task))
    if len(moves) > MAX_HISTORY:
        return []
    move = 0
    opening = re.match(r"^\s*(?:请)?(?:打开|访问|open|visit)\s*https?://[^\s，；。;,]+", task, re.I)
    cursor = opening.end() if opening else 0
    lines = text.strip().splitlines()
    if not 1 <= len(lines) <= MAX_LINES + len(moves):
        return []
    try:
        plan = [json.loads(line, object_pairs_hook=unique_object) for line in lines]
    except (RecursionError, ValueError):
        return []
    if sum(not isinstance(row, dict) or "history" not in row for row in plan) > MAX_LINES:
        return []
    for index, item in enumerate(plan):
        if not isinstance(item, dict):
            return []
        if item.keys() == {"handoff"} and item["handoff"] is True:
            return plan[:index] if index == len(plan) - 1 and _possible_history(plan[:index]) else []
        if item.keys() == {"history"}:
            if (move >= len(moves) or moves[move].end() <= cursor
                    or item["history"] != history_direction(moves[move])
                    or SCROLL.search(task, cursor, moves[move].start())
                    or re.search(r"点击|输入|键入|按下|\b(?:click|fill|type)\b", task[cursor:moves[move].start()], re.I)):
                return []
            cursor = moves[move].end()
            move += 1
            continue
        if item.keys() == {"scroll"}:
            dy = item["scroll"]
            requested = next(scrolls, None)
            if (type(dy) != int or not 0 < abs(dy) <= 2400 or not requested or requested.start() < cursor
                    or signed_pixels(requested) != dy
                    or move < len(moves) and moves[move].end() <= requested.start()):
                return []
            cursor = requested.end()
            continue
        if item.keys() not in ({"search"}, {"search", "enter"}, {"fill"}, {"link"}, {"link", "site"}, {"check"}):
            return []
        if "enter" in item and (item["enter"] is not True or not re.search(r"回车|回車|\b(?:enter|return)\b", task, re.I)):
            return []
        if "check" in item and not CONDITIONAL.search(task):
            return []
        for name, value in list(item.items()):
            if name == "enter":
                continue
            if (not isinstance(value, str) or not value.strip() or value.strip() != value or not value.isprintable()
                    or len(value) > 150 or value.casefold() not in task.casefold()):
                return []
            if name in ("fill", "search") and value not in task:
                return []
            if name == "site" and not re.fullmatch(r"[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}", value):
                return []
            if name not in ("check", "site"):
                left = r"(?<![a-zA-Z0-9_])" if re.match(r"[a-zA-Z0-9_]", value) else ""
                right = r"(?![a-zA-Z0-9_])" if re.search(r"[a-zA-Z0-9_]$", value) else ""
                match = re.search(left + re.escape(value) + right, task[cursor:], re.I if name == "link" else 0)
                if not match:
                    return []
                prefix = task[cursor:cursor + match.start()]
                if name in {"search", "fill"} and not re.search(r"搜|查|输入|键入|\b(?:type|fill|search|enter)\b", prefix, re.I):
                    return []
                if name in {"search", "fill"}:
                    trailing = task[cursor + match.end():]
                    if name == "search" and not _search_requested(prefix, trailing, item.get("enter")):
                        return []
                    if (re.match(r"\s+(?!(?:and|then|in|into|on|using|click|press)\b)[a-z0-9_]", trailing, re.I)
                            or (prefix.endswith(("“", '"', "「")) and not trailing.startswith(("”", '"', "」")))):
                        return []
                if name == "link" and not re.search(r"点|链接|打开|进入|\b(?:link|click|open|follow)\b", prefix + task[cursor + match.end():cursor + match.end() + 8], re.I):
                    return []
                if name == "link":
                    domains = re.findall(r"(?<![\w.])(?:[a-z0-9-]+\.)+[a-z]{2,}(?![a-z0-9.-])",
                                         re.sub(r"https?://\S+", "", prefix, flags=re.I), re.I)
                    if len(set(domains)) == 1:
                        if item.get("site", domains[0]).casefold() != domains[0].casefold():
                            return []
                        item["site"] = domains[0]
                if SCROLL.search(prefix) or (move < len(moves) and moves[move].end() <= cursor + match.start()):
                    return []
                cursor += match.end()
    return plan if _possible_history(plan) else []


def page_ok(view):
    if (not isinstance(view, dict) or view.get("restricted") is not False or view.get("http_status") != 200
            or not isinstance(view.get("url"), str) or not isinstance(view.get("title", ""), str)):
        return False
    url = urlsplit(view.get("url", ""))
    return (url.scheme in ("http", "https") and bool(url.hostname) and not url.username and not url.password
            and not UNSAFE.search(unquote(url.path)) and type(view.get("page_revision")) is int
            and isinstance(view.get("viewport"), dict) and isinstance(view.get("elements"), list)
            and all(isinstance(row, dict) and isinstance(row.get("text", ""), str) for row in view["elements"]))


def controls(view, kind):
    return [e for e in view["elements"] if e.get("kind") == kind and e.get("in_view") is True]


def one(rows):
    return rows[0] if len(rows) == 1 else None


def _text(label):
    return " ".join(label.split()).casefold()


def links(view, command):
    """Return only named anchor candidates. The decider cannot invent a ref."""
    wanted = _text(command["link"])
    if view.get("target_pending") or any(_text(name) == wanted for name in view.get("ambiguous_links", [])):
        return []
    site = command.get("site", "").casefold()
    current = urlsplit(view["url"]).hostname
    if site and site.removeprefix("www.") == current.removeprefix("www."):
        site = current
    groups = [[], [], []]
    for e in view["elements"]:
        href, label = e.get("href") or "", e.get("text") or ""
        if e.get("tag") != "a" or e.get("excluded") or not label or not href.startswith(("https://", "http://")):
            continue
        dest = urlsplit(href)
        if (not dest.hostname or dest.username or dest.password or UNSAFE.search(unquote(href) + " " + label)
                or dest.hostname != current and not site):
            continue
        normalized = _text(label)
        if site and site != dest.hostname and (dest.hostname != current or
                not re.search(r"(?<![\w.-])" + re.escape(site) + r"(?![\w.-])", normalized)):
            continue
        if wanted == normalized:
            groups[0].append(e)
        elif normalized.startswith(wanted + " ") and normalized[len(wanted):].lstrip()[:1] in ("—", "-", "–", ":", "|"):
            groups[1].append(e)
        elif re.search(r"(?<![a-z0-9_])" + re.escape(wanted) + r"(?![a-z0-9_])", normalized):
            groups[2].append(e)
    matches = next((group for group in groups if group), [])
    if len(matches) > 1 and len({(_text(row["text"]), row["href"]) for row in matches}) == 1 and len(matches[0]["href"]) < 180:
        return [next((row for row in matches if row.get("in_view")), matches[0])]
    return matches


def verified(step, before, after):
    """A positive receipt is required before a queued command is considered."""
    if not page_ok(after) or after["page_revision"] <= before["page_revision"]:
        return False
    if "scroll" in step:
        result = after.get("scroll") or {}
        return (after["url"] == before["url"] and result.get("matched") is True
                and result.get("requested") == step["scroll"]
                and result.get("after") == after["viewport"].get("y"))
    if "fill" in step:
        field = one(controls(after, "search"))
        return (after["url"] == before["url"] and after.get("value_matched") is True
                and field and field.get("value") == step["fill"])
    old, new = urlsplit(before["url"]), urlsplit(after["url"])
    if new == old or not after.get("url_changed"):
        return False
    if "history" in step:
        visit = step.get("visit")
        index = before.get("history_index")
        return bool(visit and type(index) is int and step["history"] in ("back", "forward")
                    and index + (-1 if step["history"] == "back" else 1) == visit["index"]
                    and old.scheme == "https" and new[:2] == old[:2] and after.get("history_matched") is True
                    and after.get("history_index") == visit["index"] and after["url"] == visit["url"]
                    and after.get("title") == visit["title"] and after.get("h1", "") == visit["h1"])
    if "submit" in step:
        values = [v for row in parse_qs(new.query).values() for v in row]
        return (new.hostname == old.hostname or new.hostname.endswith("." + old.hostname.removeprefix("www."))) and (
            step["submit"] in values or _text(step["submit"]) in _text(after.get("title", "")))
    if "link" in step:
        site = step.get("site", "").casefold()
        if site and site.removeprefix("www.") == old.hostname.removeprefix("www."):
            site = old.hostname
        if site and new.hostname != site:
            return False
        href = step["href"]
        if new.fragment and new._replace(fragment="") == old._replace(fragment=""):
            return (href == after["url"] and bool((after.get("anchor") or {}).get("in_view")))
        if href == after["url"] and len(href) < 180:
            return True
        # A search engine redirect or canonicalized URL needs destination evidence.
        return (new.hostname == (site or urlsplit(href).hostname)
                and _text(step["link"]) in _text(after.get("title", "") + " " + after.get("h1", "")))
    return False
