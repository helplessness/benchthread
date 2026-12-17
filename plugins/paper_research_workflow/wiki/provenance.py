"""Evidence checks shared by staging, review, reading and diagnostics."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import hashlib
import os
from pathlib import Path
import re
import unicodedata


def normalize(value):
    return " ".join(unicodedata.normalize("NFKC", str(value or "")).replace("\u00ad", "").split())


def citation_text(value):
    """Compare PDF glyphs, without flattening exponents, subscripts or unit case."""
    text = unicodedata.normalize("NFC", str(value or "")).replace("\u00ad", "")
    text = re.sub("[ﬀ-ﬆµ！-～]", lambda m: unicodedata.normalize("NFKC", m[0]), text)
    return " ".join(text.split())


def ensure_references(ensure, doc_id, *, fact_ids=(), chunk_ids=()):
    """Drain explicitly omitted references, respecting the library's per-call limit."""
    facts, chunks = list(dict.fromkeys(fact_ids)), list(dict.fromkeys(chunk_ids))
    total = len(facts) + len(chunks)
    result = {}
    batches = 0
    while facts or chunks:
        batch = dict(ensure(doc_id, chunk_ids=chunks, **({"fact_ids": facts} if facts else {})) or {})
        batches += 1
        if not result:
            result = dict(batch)
        else:
            for key in ("fact_evidence_ids", "chunk_evidence_ids"):
                result.setdefault(key, {}).update(batch.get(key) or {})
            for key in ("missing_fact_ids", "missing_chunk_ids", "invalid_fact_ids", "invalid_chunk_ids",
                        "inactive_evidence_ids", "mismatched_evidence_ids"):
                result.setdefault(key, []).extend(batch.get(key) or [])
            for key in ("existing_count", "created_count", "missing_count", "processed_count",
                        "inactive_count", "mismatched_count"):
                result[key] = result.get(key, 0) + batch.get(key, 0)
            result["error"] = result.get("error") or batch.get("error", "")
            result["enabled"] = result.get("enabled", True) and batch.get("enabled", True)
        rest = batch.get("omitted_fact_ids") or [], batch.get("omitted_chunk_ids") or []
        if len(rest[0]) + len(rest[1]) >= len(facts) + len(chunks):
            result["error"] = "证据同步未取得进展"
            break
        facts, chunks = rest
    result.update(requested_count=total, batches=batches, capped=bool(facts or chunks),
                  omitted_count=len(facts) + len(chunks), omitted_fact_ids=facts, omitted_chunk_ids=chunks)
    return result


def source_text(record):
    chunk = record.metadata.get("paper_chunk")
    if record.metadata.get("paper_fact") and not chunk:
        # The first line of a fact's content is the proposed claim, not its proof.
        return (record.metadata.get("paper_anchor") or {}).get("excerpt") or ""
    return (chunk.get("text") if isinstance(chunk, dict) else "") or record.content


def _integer(value):
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return 0


def _quoted_pages(chunk, quote):
    """Offsets in older library records are local to a unit, not the whole chunk."""
    pages = {}
    raw = str(chunk.get("text") or "")
    cursor = 0
    previous = 0
    declared = [_integer(v) for v in chunk.get("source_pages") or []]
    span = [_integer(v) for v in chunk.get("page_span") or []]
    for offset in chunk.get("source_offsets") or []:
        if not isinstance(offset, dict) or not all(
                type(offset.get(k)) is int and offset[k] >= 0 for k in ("start_char", "end_char")):
            return ()
        page = _integer(offset.get("page"))
        end = cursor + _integer(offset.get("end_char")) - _integer(offset.get("start_char"))
        if (not page or page < previous or end <= cursor or end > len(raw)
                or (end < len(raw) and raw[end:end + 2] != "\n\n")):
            return ()
        previous = page
        pages.setdefault(page, []).append(raw[cursor:end])
        cursor = end + 2
    if (cursor != len(raw) + 2 or not quote or not pages
            or (declared and set(declared) != set(pages))
            or (span and (min(pages), max(pages)) != (span[0], span[-1]))):
        return ()
    lines = [(p, citation_text(" ".join(parts)).casefold()) for p, parts in pages.items()]
    text = " ".join(line for _, line in lines)
    first = text.find(quote)
    if first < 0 or text.find(quote, first + 1) != -1:
        return ()
    cursor = 0
    matched = []
    for page, line in lines:
        if cursor < first + len(quote) and cursor + len(line) > first:
            matched.append(page)
        cursor += len(line) + 1
    if any(b != a + 1 for a, b in zip(matched, matched[1:])):
        return ()
    return matched


def _numeric_match(cell, value):
    from .table_reading import matches
    return matches(cell, value)


def _table_line(line):
    from .measurements import text

    return [text(item) for item in line.strip().strip("|").split("|")]


def table_anchor(chunk, scope):
    """Match an unambiguous quoted row and value. A coordinate is not a support verdict."""
    if chunk.get("table_alignment_status") != "aligned":
        return {"issue": "table_alignment"}
    lines = [line for line in str(chunk.get("text") or "").splitlines() if "|" in line]
    if len(lines) < 2:
        return {"issue": "table_row"}
    headers = chunk.get("headers") or _table_line(lines[0])
    rows = [_table_line(line) for line in lines[1:] if not re.fullmatch(r"[| :\t-]+", line)]
    from .measurements import text

    quote = text(scope.get("source_quote")).strip("| ").casefold()
    matches = [(i, row) for i, row in enumerate(rows, 1) if quote and
               (quote in " | ".join(row).casefold() or " | ".join(row).casefold() in quote)]
    if len(matches) != 1:
        return {"issue": "table_row"}
    index, row = matches[0]
    if len(row) != len(headers) or len(headers) < 2:
        return {"issue": "table_alignment"}
    result = {"row_index": index, "row": row, "headers": headers}
    metrics = scope.get("metrics") or []
    if len(metrics) != 1 or not isinstance(metrics[0], dict):
        return result
    metric = metrics[0]
    from .table_reading import candidates

    hits = candidates(row, headers, scope)
    if len(hits) != 1:
        return dict(result, issue="table_value")
    col, part, uncertainty = hits[0]
    return dict(result, column_index=col + 1, header=headers[col], cell=row[col],
                unit=metric.get("unit", ""), value_part=part, has_uncertainty=uncertainty)


def changed(link, record):
    return bool((link.get("source_hash") and link["source_hash"] != record.content_hash)
                or (link.get("source_version") and link["source_version"] != record.source_version))


def locate_chunk(scope, chunk):
    quote = citation_text(scope.get("source_quote")).casefold()
    page = _integer(chunk.get("page"))
    span = chunk.get("page_span") or []
    multi = len(set(chunk.get("source_pages") or span)) > 1
    found = bool(quote and quote in citation_text(chunk.get("text")).casefold())
    result = {"page": page, "quote_match": found, "precision": "page" if page else "document"}
    if multi:
        resolved = _quoted_pages(chunk, quote) if found else ()
        result.update(page=resolved[0] if resolved else 0, page_span=span,
                      precision="page" if resolved else "range")
        if resolved and len(resolved) > 1:
            result.update(page_span=[resolved[0], resolved[-1]], precision="span")
    if quote and not found:
        result["issue"] = "quote_not_found"
    elif quote and multi and not result["page"]:
        result["issue"] = "page_ambiguous"
    if chunk.get("table_id"):
        result.update(table_id=chunk["table_id"], precision="table")
        if quote and found and scope.get("metrics"):
            result.update(table_anchor(chunk, scope))
            if result.get("row_index"):
                result["precision"] = "cell" if result.get("column_index") else "row"
    return result


def locate(claim, record):
    scope = claim.get("scope") or {}
    chunk = record.metadata.get("paper_chunk")
    if isinstance(chunk, dict) and chunk:
        return locate_chunk(scope, chunk)
    fact = (record.metadata.get("paper_fact") or {}).get("attributes") or {}
    primary = next(iter(record.citations), {})
    page = _integer(primary.get("page") or fact.get("page"))
    result = {"page": page, "precision": "page" if page else "document"}
    if primary.get("table_id"):
        result.update(precision="table", table_id=primary["table_id"])
    if primary.get("row_index"):
        result.update(precision="row", row_index=primary["row_index"])
    if fact.get("table_id"):
        result.update(table_id=fact["table_id"], precision="table")
        if fact.get("table_alignment_status") == "aligned":
            for key in ("row_index", "column_index", "header"):
                if fact.get(key):
                    result[key] = fact[key]
            cells = fact.get("row_object") or {}
            if isinstance(cells, dict) and cells and len(cells) == _integer(fact.get("expected_column_count")):
                result.update(headers=list(cells), row=list(cells.values()))
            if result.get("row_index"):
                result["precision"] = "cell" if result.get("column_index") else "row"
        else:
            result["issue"] = "table_alignment"
    # User-imported extraction quotes are claims, not an independent copy of PDF text.
    if record.metadata.get("extraction_source"):
        result["issue"] = "imported_locator"
    return result


def snapshot(workdir, ids):
    from tcode_agent.evidence import EvidenceStore

    records = EvidenceStore.get_many(ids, workdir=str(workdir))
    return {eid: records[eid].source_version if eid in records and records[eid].status == "active" else ""
            for eid in sorted(ids)}


def is_background(claim):
    return (claim.get("origin") == "model_background"
            and (claim.get("scope") or {}).get("source_kind") == "model_knowledge"
            and not claim.get("evidence_ids") and not claim.get("evidence_links"))


def claim_snapshot(proposal, claim):
    """A merged proposal can cite different revisions of the same evidence ID."""
    validation = proposal["validation"]
    return validation.get("claim_snapshots", {}).get(claim.get("claim_id"), validation.get("evidence_snapshot"))


def selected_claims(review, selection=None):
    for op in review["operations"]:
        pick = selection["operations"][op["operation_index"]] if selection else None
        if pick and op["is_new"] and not pick["include_operation"]:
            continue
        for change in op["claim_changes"]:
            if pick and change["change_id"] not in pick["accepted_claim_change_ids"]:
                continue
            if change["after"]:
                yield change["after"]


def document_problem(records, workdir):
    """Re-read each managed PDF once. Thumbnail availability is not a release gate."""
    from tcode_agent.tools.file_inspection import open_regular_file_no_symlinks

    root = Path(workdir).resolve()
    verified = {}
    for record in records:
        meta = record.metadata
        if not (meta.get("paper_doc_id") or meta.get("extraction_source")):
            continue
        expected = (meta.get("asset_sha256") or {}).get(record.source_path) or meta.get("source_sha256")
        if not expected:
            continue  # Legacy references without a file fingerprint have text-only checks.
        if record.source_path not in verified:
            try:
                path = (root / record.source_path).resolve()
                if not path.is_relative_to(root) or path.suffix.lower() != ".pdf":
                    return "引用的论文不在当前工作区内"
                fd, before = open_regular_file_no_symlinks(path, canonical=True)
                with os.fdopen(fd, "rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                    after = path.stat(follow_symlinks=False)
                    if not os.path.samestat(before, after) or before.st_mtime_ns != after.st_mtime_ns:
                        return "核对期间原文已被改动，请重新审核"
                verified[record.source_path] = digest
            except (OSError, RuntimeError, ValueError):
                return "原文 PDF 不可用，请先恢复来源"
        if verified[record.source_path] != expected:
            return "原文 PDF 版本已变化，请核对来源并重新生成建议"
    return ""


def review_problem(claim, records, baseline):
    ids = claim.get("evidence_ids") or []
    if not ids:
        return ""
    scope = claim.get("scope") or {}
    for eid in ids:
        record = records.get(eid)
        if not record or record.status != "active":
            return "原文证据不可用，已缺失、过期、撤回或被替代"
        if baseline is not None and baseline.get(eid) != record.source_version:
            return "原文证据版本已变化或生成建议时不可用，请重新生成建议"
        doc = record.metadata.get("paper_doc_id") or (record.artifact_refs or {}).get("doc_id")
        if doc and scope.get("source_doc_id") and doc != scope["source_doc_id"]:
            return "证据来自不同的来源文档"
    for link in claim.get("evidence_links") or []:
        if link["evidence_id"] in records and changed(link, records[link["evidence_id"]]):
            return "原文证据版本已变化，请核对并重新生成建议"
    return ""


def assess(claim, records, *, pool=None):
    """Coverage is independent of support. Do not rewrite the user's reviewed claim."""
    links = {link["evidence_id"]: link for link in claim.get("evidence_links", [])}
    ids = list(dict.fromkeys([*claim.get("evidence_ids", []), *links]))
    missing, inactive, drift, valid, opposed = [], [], [], [], []
    linked = (claim.get("scope") or {}).get("review_source")
    for eid in ids:
        record = records.get(eid)
        link = links.get(eid, {})
        if not record:
            missing.append(eid)
        elif record.status != "active":
            inactive.append(eid)
        elif changed(link, record):
            drift.append(eid)
        elif linked and pool is not None and _linked_problem(claim, records, pool):
            drift.append(eid)
        elif link.get("relation", "supports") == "supports":
            valid.append(eid)
        elif link.get("relation") == "contradicts":
            opposed.append(eid)
    state = ("none" if not ids else "missing" if len(missing) == len(ids) else "partial" if missing
             else "inactive" if inactive else "changed" if drift else "complete")
    support = claim.get("support_status") or "manual_unverified"
    if not valid:
        if inactive and all(records[eid].status == "retracted" for eid in inactive):
            support = "retracted"
        elif missing or inactive or drift:
            support = "stale"
        elif opposed:
            support = "conflicting"
        elif support == "supported":
            support = "partially_supported" if ids else "manual_unverified"
    elif opposed:
        support = "conflicting"
    elif state != "complete" and support == "supported":
        support = "partially_supported"
    return {"evidence_state": state, "missing_evidence_ids": missing, "inactive_evidence_ids": inactive,
            "changed_evidence_ids": drift, "supporting_evidence_ids": valid, "opposing_evidence_ids": opposed,
            "effective_support_status": support}


WARNING_LABELS = {
    "none": "没有引用", "partial": "部分引用缺失", "missing": "引用缺失",
    "inactive": "证据已停用", "changed": "原文或定位已变化", "contradiction": "存在相反证据",
    "context_only": "仅背景，不能直接支持结论", "model_knowledge": "未经原文核实的模型常识",
    "imported_locator": "导入摘录，需核对原文", "table_alignment": "表格行列未对齐",
    "table_row": "表格行不唯一", "table_value": "数值或列不唯一", "quote_not_found": "未匹配到引文",
    "page_ambiguous": "仅定位到页码范围", "attribution_pending": "对象待归属",
    "source_chunk_unavailable": "原文片段不可用", "quote_ambiguous": "原文多处出现同一摘录",
    "verification_issue": "数值或单位需复核", "cross_paper_difference": "不同论文的数值有差异，非矛盾判定",
}


def _linked_problem(claim, records, pool):
    from .review_sources import recheck
    return recheck(claim, records, pool)


def annotate(claims, workdir, *, records=None, pool=None):
    """Produce a live, read-only projection, without changing saved review decisions."""
    from tcode_agent.evidence import EvidenceStore
    from .measurements import current_issue

    if records is None:
        ids = {eid for claim in claims for eid in claim.get("evidence_ids", [])}
        records = EvidenceStore.get_many(ids, workdir=str(workdir))
    if pool is None and any((c.get("scope") or {}).get("review_source") for c in claims):
        from .review_sources import contexts
        pool = contexts(records, workdir)
    result = []
    for claim in claims:
        assessment = assess(claim, records, pool=pool)
        scope = claim.get("scope") or {}
        anchors = [locate(claim, records[eid]) for eid in claim.get("evidence_ids", []) if eid in records]
        if scope.get("review_source") and assessment["evidence_state"] == "complete":
            from .review_sources import resolve
            # Keep the page projection small: no extra passage, IDs or notes.
            anchors = [{k: v for k, v in resolve(claim, records[eid], pool)[2].items()
                        if k in {"page", "page_span", "precision", "table_id", "row_index", "column_index", "issue"}}
                       for eid in claim.get("evidence_ids", []) if eid in records]
        issues = list(dict.fromkeys(a["issue"] for a in anchors if a.get("issue")))
        if scope.get("attribution_pending"):
            issues.append("attribution_pending")
        verification = current_issue(claim, records, anchors=anchors)
        if verification:
            issues.append("verification_issue")
        if scope.get("source_kind") == "model_knowledge":
            issues.append("model_knowledge")
        if assessment["evidence_state"] == "complete" and not assessment["supporting_evidence_ids"]:
            issues.append("contradiction" if assessment["opposing_evidence_ids"] else "context_only")
        if assessment["evidence_state"] != "complete" and not (
                assessment["evidence_state"] == "none" and "model_knowledge" in issues):
            issues.append(assessment["evidence_state"])
        if assessment["opposing_evidence_ids"] and "contradiction" not in issues:
            issues.append("contradiction")
        if issues and assessment["effective_support_status"] == "supported":
            assessment["effective_support_status"] = "partially_supported"
        brief = [{k: v for k, v in a.items() if k not in {"row", "headers"}} for a in anchors[:3]]
        result.append({**claim, **assessment, "evidence_warnings": issues, "source_anchors": brief,
                       **({"verification_issue": verification} if verification else {})})
    compare_measurements(result)
    for projected in result:
        projected["source_warnings"] = [WARNING_LABELS.get(code, code) for code in projected["evidence_warnings"]]
    return result


def compare_measurements(claims):
    """Flag differences, not contradictions: missing conditions can explain them."""
    groups = {}
    for c in claims:
        scope = c.get("scope") or {}
        if (c["evidence_state"] != "complete" or scope.get("attribution_pending") or scope.get("verification_issue")
                or not scope.get("source_doc_id") or c["opposing_evidence_ids"]):
            continue
        measurement = scope.get("measurement")
        participant = measurement.get("participant") if isinstance(measurement, dict) else ""
        for metric in scope.get("metrics") or []:
            if not isinstance(metric, dict) or metric.get("value") is None or not metric.get("metric"):
                continue
            key = (c.get("page_id"), normalize((scope.get("entity") or {}).get("canonical_key")
                                               if isinstance(scope.get("entity"), dict) else scope.get("entity_name")),
                   normalize(metric["metric"]).casefold(), normalize(metric.get("unit")),
                   normalize(participant), normalize(scope.get("conditions")), normalize(scope.get("assay")))
            try:
                value = Decimal(str(metric["value"]))
                if not value.is_finite():
                    continue
            except InvalidOperation:
                continue
            groups.setdefault(key, []).append((scope["source_doc_id"], value, c))
    for group in groups.values():
        if len({d for d, _, _ in group}) < 2 or len({v for _, v, _ in group}) < 2:
            continue
        for doc, value, claim in group:
            others = []
            for d, v, other in group:
                if d != doc and v != value and other["claim_id"] not in others:
                    others.append(other["claim_id"])
                    if len(others) == 8:
                        break
            if others and not claim.get("compare_claim_ids"):
                claim["compare_claim_ids"] = others
                claim["evidence_warnings"].append("cross_paper_difference")
