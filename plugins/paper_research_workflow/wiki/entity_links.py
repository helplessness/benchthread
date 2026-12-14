"""Inline navigation between pages in the same Wiki."""

import re
import unicodedata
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


def _reading_text(page):
    """Only index displayed prose, not evidence IDs, raw URLs or private notes."""
    yield page.get("summary") or ""
    start = 0
    content = page.get("content") or ""
    for protected in PROTECTED.finditer(content):
        yield content[start:protected.start()]
        start = protected.end()
    yield content[start:]
    for claim in page.get("claims") or []:
        yield claim.get("statement") or ""
        fields = (claim.get("scope") or {}).get("profile_fields")
        if isinstance(fields, dict):
            yield from (value for value in fields.values() if isinstance(value, str))
    for reference in (page.get("article") or {}).get("references") or []:
        yield reference.get("abstract") or ""


def _fold(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def _word(char):
    return char.isascii() and (char.isalnum() or char in "_-")


def reading_links(page, candidates):
    """Resolve visible labels for this response only, without modifying the Wiki."""
    text = "\n".join(_fold(part) for part in _reading_text(page))
    explicit = {item["page_id"] for item in linked_pages(page.get("content") or "")}
    readable = set()
    # Filter by prefixes present in the article before constructing the trie.
    # Avoid a workspace-sized regex or scanning all prose once per alias.
    prefixes = {text[i:i + 2] for i in range(len(text) - 1)}
    excluded = {_fold(term) for term in [page["title"], *page.get("aliases", [])]}
    trie = {}
    for pid, title, kind, aliases in candidates:
        if pid in explicit:
            readable.add(pid)
        if pid == page["page_id"]:
            continue
        for label in (title, *aliases):
            term = _fold(label)
            if len(term) < 2 or term in excluded or term[:2] not in prefixes or len(term) > len(text):
                continue
            node = trie
            for char in term:
                node = node.setdefault(char, {})
            # Keep ambiguity even when a third page claims the same alias.
            prior = node.setdefault(None, (pid, title, kind, label))
            if prior and prior[0] != pid:
                node[None] = None

    by_id = {}
    for start, char in enumerate(text):
        if char not in trie or (start and _word(text[start - 1])):
            continue
        node = trie[char]
        pos = start + 1
        while pos < len(text) and text[pos] in node:
            node = node[text[pos]]
            pos += 1
            if node.get(None) and (pos == len(text) or not _word(text[pos])):
                pid, title, kind, label = node[None]
                entry = by_id.setdefault(pid, {
                    "page_id": pid, "title": title, "page_type": kind, "labels": [],
                })
                if label not in entry["labels"]:
                    entry["labels"].append(label)
    return {"inline_entities": list(by_id.values()), "readable_link_ids": sorted(readable)}
