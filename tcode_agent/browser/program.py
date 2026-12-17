"""Closed, public browsing programs. No stored credentials, form values or element IDs."""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from .sequence import CONDITIONAL, UNSAFE, literal_plan, unsupported_request
from .trail import verified_returns

_URL = re.compile(r"https://(?:[a-z0-9-]+\.)+[a-z]{2,}/[a-z0-9._/-]*", re.I)
_LITERAL = re.compile(r"[\w .+()/-]{1,100}")
_REPORT = re.compile(r"[，。；,;]\s*(?:最后)?(?:请)?(?:告诉我|返回|报告|给出|回答|显示)(?:当前|最后(?:的)?|最终(?:的)?)?(?:网页|页面|文档|结果页)?(?:的)?标题[。.]?\s*$")


def _safe(text):
    return bool(isinstance(text, str) and text == text.strip() and _LITERAL.fullmatch(text)
                and not UNSAFE.search(text) and not unsupported_request(text) and not CONDITIONAL.search(text))


def public_entry(value):
    return (isinstance(value, str) and len(value) <= 200 and _URL.fullmatch(value)
            and not UNSAFE.search(value) and not unsupported_request(value) and ".." not in value
            and not re.search(r"[0-9a-z_-]{32,}", value, re.I))


@dataclass(frozen=True)
class BrowserProgram:
    url: str
    steps: tuple[tuple[str, str | int], ...]
    title: bool = False

    @classmethod
    def parse(cls, request):
        if not isinstance(request, str) or len(request) > 1400:
            return None
        task, title = _REPORT.subn("", request)
        match = re.match(r"^\s*(?:请)?(?:打开|访问|open|visit)\s*(https://[^\s，。；,;]+)[\s，。；,;]+", task, re.I)
        if not match or not public_entry(match[1]) or not (plan := literal_plan(task)):
            return None
        if (len(plan) + sum("search" in op for op in plan) > 14
                or any(len(op) != 1 or not ("scroll" in op or "history" in op or _safe(op.get("search", op.get("link"))))
                       for op in plan)):
            return None
        return cls(match[1], tuple(next(iter(op.items())) for op in plan), bool(title))

    @property
    def plan(self):
        return [{op: value} for op, value in self.steps]

    @property
    def parameters(self):
        return [value for op, value in self.steps if op == "search"]

    def template(self):
        # Persistence is opt-in. A search slot always needs fresh user input.
        return {"v": 1, "url": self.url, "title": self.title,
                "steps": [[op, None if op == "search" else value] for op, value in self.steps]}

    @classmethod
    def render(cls, template, parameters):
        if (type(template) is not dict or set(template) != {"v", "url", "title", "steps"}
                or type(template["v"]) is not int or template["v"] != 1 or not public_entry(template["url"])
                or type(template["title"]) is not bool or not isinstance(template["steps"], list)
                or not 1 <= len(template["steps"]) <= 14 or not all(_safe(p) for p in parameters)):
            return None
        parts = [f'打开 {template["url"]} ']
        index = 0
        for step in template["steps"]:
            if not isinstance(step, list) or len(step) != 2:
                return None
            op, value = step
            if op == "search" and value is None and index < len(parameters):
                parts.append(f"搜索“{parameters[index]}”")
                index += 1
            elif op == "link" and _safe(value):
                parts.append(f"点击链接“{value}”")
            elif op == "history" and value in ("back", "forward"):
                parts.append("后退一次" if value == "back" else "前进一次")
            elif op == "scroll" and type(value) is int and 0 < abs(value) <= 2400:
                parts.append(f"向{'上' if value < 0 else '下'}滚动 {abs(value)} 像素")
            else:
                return None
        if template["title"]:
            parts.append("告诉我页面标题")
        text = "，".join(parts)
        parsed = cls.parse(text)
        return text if index == len(parameters) and parsed and parsed.template() == template else None

    def report(self, receipts):
        """Produce text only for a complete, locally re-verified exact sequence."""
        rows = list(receipts)
        if not rows or rows[0].get("action") != "open" or rows[0].get("url") != self.url:
            return ""
        origin = urlsplit(self.url)[:2]
        cursor = 1
        for op, value in self.steps:
            if cursor >= len(rows):
                return ""
            row = rows[cursor]
            if op == "search":
                cursor += 1
                if (row.get("action") != "fill" or row.get("input") != value or not row.get("value_matched")
                        or cursor >= len(rows) or rows[cursor].get("action") != "click"
                        or rows[cursor].get("kind") != "submit" or not rows[cursor].get("url_changed")):
                    return ""
            elif op == "link":
                if (row.get("action") != "click" or row.get("kind") != "a" or not row.get("url_changed")
                        or (row.get("control") or "").casefold() != value.casefold()):
                    return ""
            elif op == "history":
                if row.get("action") != value or row.get("history_matched") is not True:
                    return ""
            elif op == "scroll":
                delta = row.get("scroll") or {}
                if (row.get("action") != "scroll" or not delta.get("matched") or delta.get("requested") != value
                        or delta.get("after") != (row.get("viewport") or {}).get("y")):
                    return ""
            else:
                return ""
            cursor += 1
        if cursor != len(rows) or any(urlsplit(row["url"])[:2] != origin for row in rows) or not verified_returns(rows):
            return ""
        title = rows[-1].get("title", "")
        if (not isinstance(title, str) or not title.strip() or not title.isprintable() or len(title) > 180
                or re.search(r"[<>\\\[\]\x60]|https?://", title, re.I)):
            return ""
        summary = f"已在内置浏览器完成 {len(rows)} 步，当前页面标题为「{title.strip()}」。"
        last = rows[-1].get("scroll")
        if last and type(last.get("after")) in (int, float):
            summary += f"当前滚动位置为 {last['after']} 像素。"
        return summary
