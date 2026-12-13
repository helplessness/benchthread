"""Read-only bibliography and article cross-references for the Paper Wiki."""

import re
import unicodedata
from pathlib import Path

from .paper_library_api import _PaperLibraryReader


def _abstract(reader, record) -> tuple[str, int | None]:
    metadata = record.get("metadata") or {}
    if isinstance(metadata.get("abstract"), str) and metadata["abstract"].strip():
        return metadata["abstract"].strip()[:6000], None
    path = Path((record.get("artifacts") or {}).get("text_extract_path") or "").resolve()
    if not path.is_relative_to(reader.library_root) or not path.is_file():
        return "", None
    pages = reader._read_json(path).get("pages") or []
    page_text = [unicodedata.normalize("NFKC", str(page.get("text") or "")) for page in pages[:2]]
    head = "\n".join(page_text)[:26000]
    match = re.search(
        r"^[ \t]*(?:Abstract\b|摘要)(?:[ \t]*[:：.—–-][ \t]*|[ \t]*\n[ \t]*|[ \t]+)(.{40,6000}?)"
        r"(?=^[ \t]*(?:(?:\d+\.)[ \t]*)?(?:Key[ \t]*words?\b|Introduction\b|Background\b|关键词|引言|前言))",
        head, re.I | re.M | re.S,
    )
    if not match:
        # Some journals print the abstract without an "Abstract" heading.
        # Use the affiliation line as the boundary when it is present.
        marker = re.search(
            r"(?im)^\s*(?:Key\s*words?\b|INTRODUCTION\b|Introduction\b|关键词|引言)",
            head,
        )
        if marker:
            prefix = head[:marker.start()]
            affiliation = list(re.finditer(
                r"(?im)^.*(?:University|Institute|Department|Hospital|School|Academy|Laboratory).*$",
                prefix,
            ))
            if affiliation:
                candidate = " ".join(prefix[affiliation[-1].end():].split())
                if 120 <= len(candidate) <= 6000 and candidate.count(".") >= 2:
                    page_number = 2 if len(page_text) > 1 and affiliation[-1].end() > len(page_text[0]) else 1
                    return candidate, page_number
        return "", None
    page_number = 2 if len(page_text) > 1 and match.start(1) > len(page_text[0]) else 1
    return " ".join(match[1].split()), page_number


def article_context(store, page, *, owner: bool, scope: dict) -> dict:
    source_ids = page.get("source_doc_ids") or []
    related = store.article_related_pages(page, **scope)
    paper_pages = {item["doc_id"]: item for item in related if item["page_type"] == "paper"}
    reader = _PaperLibraryReader(store.library_root)
    references = []
    tables = []
    for doc_id in dict.fromkeys(source_ids):
        paper_page = paper_pages.get(doc_id, {})
        # For shared entries the source bibliography is contextual citation
        # data; we only load the full record when its Wiki page is also shared.
        if not (owner or paper_page or page["page_type"] == "paper"):
            references.append({"doc_id": doc_id})
            continue
        try:
            record = reader.get_record(doc_id)
        except FileNotFoundError:
            references.append({"doc_id": doc_id, **paper_page})
            continue
        meta = record.get("metadata") or {}
        authors = meta.get("authors") or meta.get("author") or []
        item = {
            "doc_id": doc_id,
            "page_id": paper_page.get("page_id"),
            "title": meta.get("title") or paper_page.get("title"),
            "authors": [authors] if isinstance(authors, str) else authors,
            "journal": meta.get("journal") or meta.get("venue"),
            "year": meta.get("year") or meta.get("publication_year"),
            "doi": meta.get("doi") or (meta.get("identifiers") or {}).get("doi"),
            "pmid": meta.get("pmid") or (meta.get("identifiers") or {}).get("pmid"),
            "page_count": meta.get("page_count"),
            "pdf_available": bool(owner and record.get("pdf_path") and Path(record["pdf_path"]).is_file()),
        }
        if page["page_type"] == "paper":
            if owner and len(tables) < 20:
                path = Path((record.get("artifacts") or {}).get("tables_extract_path") or "").resolve()
                if path.is_relative_to(reader.library_root) and path.is_file() and path.stat().st_size <= 8 * 1024 * 1024:
                    for table in (reader._read_json(path).get("tables") or [])[:20 - len(tables)]:
                        matrix = table.get("matrix") or []
                        if matrix:
                            tables.append({"doc_id": doc_id, "title": item["title"], "page": table.get("page"),
                                           "label": table.get("label") or table.get("table_id"),
                                           "rows": [row[:24] for row in matrix[:61]],
                                           "truncated": len(matrix) > 61 or any(len(row) > 24 for row in matrix[:61]),
                                           "ambiguous": (table.get("column_alignment") or {}).get("status") != "aligned"})
            for claim in page.get("claims") or []:
                profile = claim.get("scope") or {}
                if profile.get("source_doc_id") != doc_id or profile.get("entity_section") != "文献信息":
                    continue
                fields = profile.get("profile_fields") or {}
                aliases = {
                    "journal": ("journal", "期刊"),
                    "year": ("year", "年份"),
                    "doi": ("doi", "DOI"),
                    "pmid": ("pmid", "PMID"),
                }
                for key, candidates in aliases.items():
                    if item.get(key):
                        continue
                    item[key] = next((fields[field] for field in candidates if fields.get(field)), None)
                if not item["authors"]:
                    authors = fields.get("authors") or fields.get("第一作者")
                    if isinstance(authors, str):
                        authors = [authors]
                    if isinstance(authors, list):
                        item["authors"] = [str(author) for author in authors if str(author).strip()]
            abstract, page_number = _abstract(reader, record)
            item["abstract"] = abstract
            if page_number:
                item["abstract_page"] = page_number
        references.append(item)
    return {
        "references": references,
        "tables": tables,
        "entities": list({item["page_id"]: item for item in related if item["page_type"] != "paper"}.values()),
    }
