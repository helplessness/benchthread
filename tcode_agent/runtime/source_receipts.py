"""Evidence depth projected from tool receipts, not from an agent's narration."""
from __future__ import annotations

import re
from urllib.parse import quote, unquote, urlsplit

from ..mcp.research_roles import recorded

LABELS = {"metadata": "题录", "abstract": "摘要", "body": "正文片段",
          "excerpt": "网页摘录", "index": "章节目录"}
DELEGATED_SOURCE_TOOLS = {"task", "task_wait", "assign_task"}
_DOI = re.compile(r"10\.\d{4,9}/[A-Za-z0-9._;:/+()\-]{1,180}", re.I)
_CITATION = re.compile(r"\[(" + "|".join(LABELS.values()) + r")\]\((https?://[^\s()<>{}]{1,512})\)")


def normalize_doi(value: object) -> str:
    if not isinstance(value, str) or len(value) > 512:
        return ""
    doi = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", unquote(value.strip()), flags=re.I).lower()
    return doi if _DOI.fullmatch(doi) else ""


def source_url(value: object) -> str:
    if not isinstance(value, str) or len(value) > 512 or re.search(r"[\s<>{}\[\]\\]", value):
        return ""
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username is not None or parsed.query:
            return ""
        if parsed.hostname in {"doi.org", "dx.doi.org"} and (doi := normalize_doi(parsed.path.lstrip("/"))):
            return "https://doi.org/" + quote(doi, safe="/-._;:+")
        return parsed._replace(path=parsed.path.replace("(", "%28").replace(")", "%29"), fragment="").geturl()
    except ValueError:
        return ""


def observed_source_records(call, *, limit: int = 12) -> list[dict]:
    get = call.get if isinstance(call, dict) else lambda key, default=None: getattr(call, key, default)
    state = get("state")
    meta = get("metadata") or {}
    if (getattr(state, "value", state) != "completed" or get("error") or get("compacted_at")
            or not isinstance(meta, dict) or meta.get("execution_skipped") or meta.get("synthetic")
            or meta.get("semantic_disposition") == "superseded_neutral"):
        return []
    tool = get("tool_name")
    if tool in DELEGATED_SOURCE_TOOLS:
        trace = meta.get("tool_trace")
        records = {}
        for entry in trace[-40:] if isinstance(trace, list) else ():
            if not isinstance(entry, dict) or entry.get("error_preview") or entry.get("state") != "completed":
                continue
            rows = entry.get("observed_source_records")
            for row in rows[:12] if isinstance(rows, list) else ():
                if not isinstance(row, dict):
                    continue
                url, level = source_url(row.get("url")), row.get("level")
                if url and isinstance(level, str) and level in LABELS:
                    records.setdefault((url, level), {
                        "url": url, "level": level, "title": str(row.get("title") or "")[:200],
                        "abstract_excerpt": str(row.get("abstract_excerpt") or "")[:600] if level == "abstract" else "",
                    })
        return list(records.values())[:limit]
    structured = meta.get("structuredContent")
    role = recorded(call)
    raw = meta.get("raw_mcp_result")
    if (role in {"search", "resolve"} and not meta.get("isError")
            and not (isinstance(raw, dict) and raw.get("isError"))
            and isinstance(structured, dict) and structured.get("ok") is not False):
        papers = structured.get("papers") if role == "search" else [structured.get("paper")]
        records = []
        for row in papers[:limit] if isinstance(papers, list) else ():
            if not isinstance(row, dict) or not isinstance(row.get("title"), str):
                continue
            doi, pmid = normalize_doi(row.get("doi")), str(row.get("pmid") or "")
            url = (source_url("https://doi.org/" + doi) if doi
                   else f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/" if re.fullmatch(r"\d{1,12}", pmid) else "")
            text = row.get("abstract")
            abstract = text.strip()[:600] if isinstance(text, str) else ""
            provider_records = row.get("source_records")
            landings = [landing for entry in (provider_records[:8] if isinstance(provider_records, list) else [])
                        if isinstance(entry, dict) and (landing := source_url(entry.get("url")))]
            records.append({"title": row["title"][:200], "doi": doi, "pmid": pmid if re.fullmatch(r"\d{1,12}", pmid) else "",
                            "landing_url": source_url(row.get("url")), "landing_urls": landings,
                            "url": url, "level": "abstract" if abstract else "metadata",
                            "abstract_excerpt": abstract})
        return records
    if tool == "webfetch" and (url := source_url(meta.get("observed_source_url"))):
        levels = meta.get("observed_source_levels")
        if isinstance(levels, list):
            return [{"url": url, "level": level} for level in LABELS if level in levels]
    return []


def checked_citations(answer: str, records: list[dict]) -> list[tuple[str, str, str]]:
    """Return explicit source labels with matching-observation status.

    Does not claim that the text surrounding a verified label is scientifically correct.
    """
    by_url: dict[str, set[str]] = {}
    for row in records:
        if row.get("url"):
            by_url.setdefault(row["url"], set()).add(row["level"])
            if row["level"] == "abstract":
                by_url[row["url"]].add("metadata")
    levels = {label: level for level, label in LABELS.items()}
    checks = []
    for label, raw_url in _CITATION.findall(answer):
        url, level = source_url(raw_url), levels[label]
        status = "observed" if level in by_url.get(url, ()) else "mismatch" if url in by_url else "unknown"
        checks.append((url, level, status))
    return checks
