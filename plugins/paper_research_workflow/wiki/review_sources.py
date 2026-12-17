"""Read-only, bounded source windows for paper review and evidence previews."""
from __future__ import annotations

import re

from . import provenance as pr


def _chunk_key(record):
    anchor = record.metadata.get("paper_anchor") or {}
    if not record.metadata.get("paper_fact") or not anchor.get("chunk_id"):
        return ""
    return "paper:" + str(anchor["chunk_id"])


def contexts(records, workdir):
    """One lookup per review, never search another document for a plausible quote."""
    from tcode_agent.evidence import EvidenceStore

    keys = {_chunk_key(r) for r in records.values() if r.status == "active"} - {""}
    extra = EvidenceStore.get_many(keys - records.keys(), workdir=str(workdir)) if keys - records.keys() else {}
    return {**extra, **records}


def linked_chunk(record, pool):
    key = _chunk_key(record)
    if not key:
        return None
    target = pool.get(key)
    if not target or target.status != "active" or record.source_type != "paper" or target.source_type != "paper":
        return None
    doc = record.metadata.get("paper_doc_id")
    anchor = record.metadata["paper_anchor"]
    chunk = target.metadata.get("paper_chunk") or {}
    if (not doc or doc != target.metadata.get("paper_doc_id") or chunk.get("doc_id") != doc
            or anchor.get("doc_id", doc) != doc or record.source_path != target.source_path
            or chunk.get("chunk_id") != anchor["chunk_id"]
            or record.metadata.get("asset_sha256") != target.metadata.get("asset_sha256")):
        return None
    return target


def window(text, quote, limit=1800):
    """Keep the whole quote when short enough, plus neighboring sentences."""
    pos = text.find(quote) if quote else 0
    start = max(0, min(pos - min(400, max(0, (limit-len(quote))//2)), len(text)-limit))
    return text[start:start+limit]


def resolve(claim, record, pool):
    scope = claim.get("scope") or {}
    fact = record.metadata.get("paper_fact") or {}
    linked = linked_chunk(record, pool)
    source = linked or record
    chunk = source.metadata.get("paper_chunk") or {}
    text = pr.citation_text(pr.source_text(source))
    quote = pr.citation_text(scope.get("source_quote"))
    statement = pr.citation_text(claim.get("statement"))
    if not quote and fact and not scope.get("reviewed_edit"):
        value = pr.citation_text(fact.get("value"))
        label = pr.citation_text(fact.get("label"))
        if value and (not statement or statement in (value, f"{label}: {value}")):
            quote = value
    if not quote and chunk and statement and statement in text:
        quote = statement
    if chunk and quote:
        loc = pr.locate_chunk({**scope, "source_quote": quote}, chunk)
    else:
        loc = pr.locate(claim, record)
    if fact and _chunk_key(record) and not linked:
        # A stale, cross-document or missing chunk cannot be replaced by a fact's label.
        if (_chunk_key(record) in pool or not quote or quote not in text
                or len(set((record.metadata.get("paper_anchor") or {}).get("page_span") or [])) > 1):
            loc["issue"] = "source_chunk_unavailable"
    if linked:
        loc.update(chunk_id=chunk["chunk_id"], source_ref=linked.evidence_id, source_version=linked.source_version)
        ref = scope.get("review_source")
        if ref and (not isinstance(ref, dict) or any(ref.get(k) != loc[k] for k in (
                "source_ref", "chunk_id", "source_version"))):
            loc["issue"] = "source_chunk_unavailable"
        elif quote and text.find(quote, text.find(quote) + 1) >= 0:
            loc["issue"] = "quote_ambiguous"
    elif scope.get("review_source"):
        loc["issue"] = "source_chunk_unavailable"
    if quote and quote not in text:
        loc["issue"] = "quote_not_found"
    if chunk.get("table_id"):
        from .table_reading import context_for

        caption = pr.citation_text(chunk.get("caption"))
        notes = chunk.get("footnotes") or str(chunk.get("text") or "").partition("Footnotes:")[2]
        if isinstance(notes, list):
            notes = " ".join(map(str, notes))
        if caption:
            loc["caption"] = caption[:800]
        if notes:
            loc["footnotes"] = pr.citation_text(notes)[:700]
        if loc.get("column_index"):
            loc["applicable_notes"] = context_for(chunk, loc)[:700]
    return window(text, quote, 2200), quote, loc


def recheck(claim, records, pool):
    ref = claim["scope"]["review_source"]
    ids = claim.get("evidence_ids") or []
    record = records.get(ids[0]) if len(ids) == 1 else None
    if record and record.status == "active" and isinstance(ref, dict):
        text, quote, anchor = resolve(claim, record, pool)
        if (quote and quote in text and not anchor.get("issue")
                and all(anchor.get(k) and anchor[k] == ref.get(k)
                        for k in ("source_ref", "source_version", "chunk_id"))):
            return ""
    return "正文片段已变更，请重新核对"


def preview(item, record, claim, pool):
    """Show independent text, not the compiler's generated fact prefix."""
    source, quote, anchor = resolve(claim, record, pool)
    item["wiki_anchor"] = anchor
    if anchor.get("issue") == "source_chunk_unavailable" or record.status != "active":
        return item
    if record.metadata.get("paper_fact"):
        item["wiki_excerpt"] = source
    if quote and quote in source:
        item["wiki_quote"] = quote
    return item


def noise(source, quote):
    """High precision only. A reference mention in a substantive sentence is not noise."""
    if not quote or source.count(quote) != 1:
        return ""
    if re.fullmatch(r"(?:[cC]?\s*©|Copyright\s*(?:©|\(c\))?)\s*(?:19|20)\d\d\s+[\w &.,-]{2,64}", quote):
        return "仅包含版权页脚"
    if re.fullmatch(r"\((?:18|19|20)\d\d[a-z]?\) [^.!?。！？]{8,250}\.", quote):
        before = source[:source.index(quote)][-200:]
        # Numbered citation with at least two surname + initial pairs immediately before year.
        if re.search(r"(?:^|\s)\d{1,4}[.)]?\s+[^\d,]{2,35},\s*[A-Z]\s*\.[^()\d]{1,120},\s*"
                     r"(?:[A-Z]\s*\.\s*){1,4}$", before):
            return "仅包含参考文献题名"
    return ""


def complete_excerpt(store, proposal, claim, replacement, actor):
    """Revalidate the exact original fragment and its expansion under the draft lock."""
    from tcode_agent.evidence import EvidenceStore
    from .store import WikiValidationError

    scope = claim.get("scope") or {}
    ids = claim.get("evidence_ids", [])
    if (claim.get("origin") != "paper_library" or not scope.get("source_fact_id")
            or scope.get("reviewed_edit") or scope.get("schema") or len(ids) != 1
            or not isinstance(replacement, str) or len(replacement) > 800):
        raise WikiValidationError("不能自动修改此记录")
    records = EvidenceStore.get_many(ids, workdir=str(store.workdir))
    if (pr.review_problem(claim, records, pr.claim_snapshot(proposal, claim))
            or pr.document_problem(records.values(), store.workdir)):
        raise WikiValidationError("原文已变更")
    pool = contexts(records, store.workdir)
    record = records[ids[0]]
    text, old, anchor = resolve(claim, record, pool)
    quote = pr.citation_text(replacement)
    label = pr.citation_text(scope.get("fact_label"))
    prefix = label + ": " if label else ""
    if (anchor.get("issue") or anchor.get("table_id") or not anchor.get("source_ref")
            or not old or len(old) < 12 or not old in quote or quote == old
            or len(quote) > len(old) + 360 or text.count(quote) != 1
            or pr.citation_text(claim["statement"]) != prefix + old
            or quote[-1] not in ".?!。！？" or re.search(r"©|https?://", quote)
            or re.search(r"[.!?。！？]\s", quote.replace(old, ""))):
        raise WikiValidationError("只可逐字补全同一处原文残句")
    trial = {**scope, "source_quote": quote, "review_source": {
        k: anchor[k] for k in ("source_ref", "source_version", "chunk_id")}}
    if recheck({**claim, "scope": trial}, records, pool):
        raise WikiValidationError("补全后的句子不能唯一定位")
    trial["reviewed_edit"] = {"actor": "wiki_reviewer:" + actor, "parent": proposal["proposal_id"],
                              "original": claim["statement"]}
    claim.update(statement=prefix + quote, scope=trial)


def _passage_identity(claim, record, pool):
    """Adjacent overlapping chunks can represent one sentence with different fact IDs."""
    scope = claim.get("scope") or {}
    if (claim.get("origin") != "paper_library" or not scope.get("source_fact_id") or scope.get("schema")
            or scope.get("reviewed_edit") or scope.get("source_doc_id") != record.metadata.get("paper_doc_id")
            or record.status != "active" or len(claim.get("evidence_links") or []) != 1
            or claim["evidence_links"][0].get("relation") != "supports"):
        return None
    linked = linked_chunk(record, pool)
    if not linked:
        return None
    _, quote, loc = resolve(claim, record, pool)
    if loc.get("issue") or loc.get("table_id") or not quote or loc.get("precision") != "page":
        return None
    chunk = linked.metadata["paper_chunk"]
    text = chunk["text"]
    if text.count(quote) != 1:
        return None
    start = text.index(quote)
    cursor = 0
    found = None
    for offset in chunk.get("source_offsets") or []:
        if (not isinstance(offset, dict) or not offset.get("unit_id")
                or not all(type(offset.get(k)) is int and offset[k] >= 0
                           for k in ("page", "start_char", "end_char"))):
            return None
        end = cursor + offset["end_char"] - offset["start_char"]
        if end <= cursor or end > len(text) or (end < len(text) and text[end:end+2] != "\n\n"):
            return None
        if cursor <= start and start + len(quote) <= end and offset["page"] == loc["page"]:
            found = (offset["page"], offset["unit_id"], offset["start_char"] + start - cursor, quote)
        cursor = end + 2
    if cursor != len(text) + 2 or not found:
        return None
    attrs = {k: v for k, v in scope.items() if k not in (
        "source_fact_id", "anchor_ids", "source_quote", "review_source", "source_chunk_id")}
    # Unordered mentions in a literal passage may be emitted in a different
    # order. Never reorder conditions, numeric data, or structured fields.
    for k in ("mutations", "related_mutations", "mentions", "tags"):
        values = attrs.get(k)
        if (isinstance(values, list) and values and all(
                isinstance(v, str) and v in quote and not v.isnumeric() for v in values)):
            attrs[k] = sorted(values)
    return (record.source_path, record.metadata.get("asset_sha256"), found, attrs)


def existing_passage(claim, prior, records, pool, workdir):
    """Under the publication lock compare only exact text on the same live page."""
    from tcode_agent.evidence import EvidenceStore

    ids = claim.get("evidence_ids") or []
    candidates = [c for c in prior if c.get("origin") == claim.get("origin") == "paper_library"
                  and c["statement"] == claim["statement"] and len(c.get("evidence_ids", [])) == 1
                  and c.get("support_status") == "supported"]
    if not candidates or len(ids) != 1:
        return ""
    target = _passage_identity(claim, records[ids[0]], pool)
    if not target or not target[0] or not target[1]:
        return ""
    old = EvidenceStore.get_many({c["evidence_ids"][0] for c in candidates}, workdir=str(workdir))
    sources = contexts(old, workdir)
    for item in candidates:
        link = next(iter(item.get("evidence_links", ())), {})
        if not link.get("source_version") or pr.review_problem(item, old, None):
            continue
        if _passage_identity(item, old[item["evidence_ids"][0]], sources) == target:
            return item["claim_id"]
    return ""
