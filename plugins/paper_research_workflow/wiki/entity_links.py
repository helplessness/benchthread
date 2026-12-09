"""Inline navigation between pages in the same Wiki."""

import re
from itertools import chain


LINK = re.compile(r"\[([^\[\]\n]+)\]\(wiki:([A-Za-z0-9_.:-]{1,180})\)")
# Skip Markdown constructs in which inserting a link could change rendering.
PROTECTED = re.compile(
    r"(?m)^ {0,3}(`{3,}|~{3,})[^\n]*\n[\s\S]*?(?:^ {0,3}\1[`~]*[ 	]*$|\Z)"
    r"|^(?: {4}|\t)[^\n]*|<!--[\s\S]*?-->"
    r"|(`+)[\s\S]*?\2|!?\[[^\n]*?\](?:\([^\n]*?\)|\[[^\n]*?\])?"
    r"|<[^>\n]*>|https?://[^\s]+|\\.",
)


def mentions(content, names, *, exact=False, limit=50):
    names = sorted(
        {name for name in names if name and not re.search(r"[\[\]\\`\n<>*_~&]", name)},
        key=lambda name: (-len(name), name),
    )
    if not names:
        return []
    pattern = re.compile(
        r"(?<![A-Za-z0-9_-])(?:" + "|".join(map(re.escape, names)) + r")(?![A-Za-z0-9_-])",
        re.IGNORECASE,
    ) if not exact else re.compile("|".join(map(re.escape, names)), re.IGNORECASE)
    results = []
    seen = set()
    start = 0
    for protected in chain(PROTECTED.finditer(content), (None,)):
        end = protected.start() if protected else len(content)
        for match in pattern.finditer(content, start, end):
            label = match.group()
            if not exact and label.casefold() in seen:
                continue
            seen.add(label.casefold())
            results.append({
                "start": match.start(), "label": label,
                "excerpt": content[max(0, match.start() - 65):match.end() + 65],
            })
            if len(results) >= limit:
                return results
        if protected:
            start = protected.end()
    return results


def insert_links(content, choices):
    """Verify all offsets against the original Markdown before inserting."""
    labels = {choice["label"] for choice in choices}
    allowed = {(m["start"], m["label"]) for m in mentions(content, labels, exact=True, limit=10000)}
    end = 0
    parts = []
    for choice in sorted(choices, key=lambda item: item["start"]):
        start, label, target = choice["start"], choice["label"], choice["page_id"]
        if start < end or (start, label) not in allowed:
            raise ValueError("正文位置已变化或不能插入链接，请重新选择")
        parts.extend((content[end:start], f"[{label}](wiki:{target})"))
        end = start + len(label)
    return "".join([*parts, content[end:]])


def linked_pages(content):
    for protected in PROTECTED.finditer(content):
        if match := LINK.fullmatch(protected.group()):
            yield {"label": match[1], "page_id": match[2]}
