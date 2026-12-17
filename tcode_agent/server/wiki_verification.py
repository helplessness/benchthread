"""Bounded evidence reasoning. No model calls on page reads, scans or saves."""
from __future__ import annotations

import asyncio
from copy import deepcopy
import hashlib
import importlib
import json
import time

from fastapi import HTTPException

from ..evidence import EvidenceStore
from . import wiki_review as review

CACHE = "verification:2026-12-v3:"
TTL = 7 * 24 * 3600
MAX_GROUP = 12
MAX_PROMPT = 16000
ACTIVE = set()


def module(store):
    return importlib.import_module(type(store).__module__.rsplit(".", 1)[0] + ".reconciliation")


def _model(store):
    from ..config.manager import ConfigManager

    try:
        ConfigManager.load(str(store.workdir))
        selection = ConfigManager.resolve_model_selection()
        return [selection.get("provider_id"), selection.get("model_id")]
    except (ValueError, RuntimeError):
        return ["", ""]


def _key(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _cached(store, key):
    entry = review.read(store, key, {})
    if entry.get("at", 0) > time.time() - TTL:
        return entry.get("result")


def _remember(store, key, result):
    # Only retain short explanations, validated edits and candidate indexes.
    with store._transaction() as db:
        db.execute("DELETE FROM meta WHERE key LIKE 'verification:%' AND json_extract(value,'$.at') < ?",
                   (time.time() - TTL,))
        db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
                   (key, json.dumps({"at": time.time(), "result": result}, ensure_ascii=False)))
        db.execute("DELETE FROM meta WHERE key IN (SELECT key FROM meta WHERE key LIKE 'verification:%' "
                   "ORDER BY json_extract(value,'$.at') DESC LIMIT -1 OFFSET 256)")


def _context(library, doc, chunk, documents):
    """Read only this document's registered artifacts. Legacy chunks lacked captions."""
    table = chunk.get("table_id")
    caption = str(chunk.get("caption") or "")
    footer = str(chunk.get("text") or "").partition("Footnotes:")[2]
    info = {"page": chunk.get("page"), "title": str(chunk.get("title") or "")[:240]}
    if table:
        info.update(table=table, caption=caption[:800], notes=footer[:700] or
                    " ".join(str(x) for x in chunk.get("footnotes") or [])[:700],
                    headers=[str(h)[:120] for h in (chunk.get("headers") or [])[:24]])
    if not library:
        return info
    try:
        if doc not in documents:
            documents[doc] = None
            documents[doc] = library.verified_document(doc)
        if not documents[doc]:
            return info
        record, pdf = documents[doc]
        stored = next((c for c in record.get("l2_chunks", []) if c.get("chunk_id") == chunk.get("chunk_id")), {})
        if not stored or stored.get("text") != chunk.get("text"):
            return info
        meta = record.get("metadata") or {}
        info["title"] = str(meta.get("title") or info["title"])[:240]
        page = int(chunk.get("page") or 0)
        if table and not caption:
            path = pdf.parent / "tables_extract.json"
            if path.is_file() and not path.is_symlink() and path.stat().st_size < 16_000_000:
                with path.open(encoding="utf-8") as f:
                    tables = json.load(f).get("tables", [])
                matches = [t for t in tables if t.get("table_id") == table and int(t.get("page") or 0) == page
                           and t.get("markdown") and t["markdown"].strip() == chunk["text"].partition("Footnotes:")[0].strip()]
                if len(matches) == 1:
                    info["caption"] = str(matches[0].get("caption") or "")[:800]
        # Local vicinity is for disambiguation, never an added source of values.
        nearby = [c for c in record.get("l2_chunks") or [] if not c.get("table_id") and c != stored
                  and page and page in (c.get("source_pages") or [c.get("page")])]
        if nearby:
            info["nearby"] = " ".join(str(c.get("text") or "")[:500] for c in nearby[:2])[:800]
    except (FileNotFoundError, ValueError, OSError, AttributeError, TypeError, KeyError):
        pass
    return info


def packet(store, library, items, options, records):
    rr = module(store)
    error = rr.provenance.document_problem(records.values(), store.workdir)
    if error:
        raise HTTPException(409, error)
    sources, rows, documents = {}, [], {}
    for row in items:
        record = records[row["evidence_id"]]
        chunk = record.metadata.get("paper_chunk") or {}
        key = row["evidence_id"]
        source = sources.get(key)
        if not source:
            source = sources[key] = _context(library, row["doc_id"], chunk, documents)
            source["index"] = len(sources) - 1
            if not source.get("headers") and row["anchor"].get("headers"):
                source["headers"] = [str(h)[:100] for h in row["anchor"]["headers"][:24]]
            if source.get("table") and not source.get("headers"):
                source["head"] = str(chunk.get("text") or "").split("\n", 1)[0][:800]
        quote = rr.provenance.citation_text(row["fields"]["quote"])
        text = rr.provenance.citation_text(rr.provenance.source_text(record))
        index = text.casefold().find(quote.casefold())
        if index < 0 or not quote:
            raise HTTPException(409, "未找到原始引文，请先核实来源")
        values = {"id": len(rows), "source": source["index"], "label": row["label"][:180],
                  "header": str(row["anchor"].get("header") or "")[:150], "issue": row["issue"][:150],
                  **{k: str(v)[:1200] for k, v in row["fields"].items()}}
        if not source.get("table"):
            values["near"] = text[max(0, index-180):index+len(quote)+180][:850]
        elif row["anchor"].get("column_index"):
            values["cell"] = {k: row["anchor"].get(k) for k in (
                "row_index", "column_index", "value_part", "cell", "header")}
        rows.append(values)
    context = list(sources.values())
    # Mentions in a cited line or caption outweigh incidental names elsewhere
    # on the page. Do not score field names or generated explanations as text.
    direct = " ".join([s.get("caption", "") for s in context] +
                      [r["quote"] + " " + r["header"] for r in rows])
    body = " ".join([s.get("nearby", "") + " " + s.get("notes", "") for s in context] +
                    [r.get("near", "") for r in rows])

    def score(o):
        labels = [o["title"], *o.get("aliases", [])]
        return (not any(r["label"] in labels for r in rows),
                not any(rr.m.mentions(s, direct) for s in labels),
                not any(rr.m.mentions(s, body) for s in labels))
    ranked = sorted(options, key=score)[:24]
    choices = [{"index": i, "title": o["title"][:140], "type": o["page_type"],
                "aliases": [v[:80] for v in o["aliases"][:4]]} for i, o in enumerate(ranked)]
    batch = {"measurements": rows, "sources": context, "choices": choices}
    for field in ("nearby","near","title"):
        if len(json.dumps(batch, ensure_ascii=False)) <= MAX_PROMPT:
            break
        for row in context if field != "near" else rows:
            row.pop(field, None)
    while len(json.dumps(batch, ensure_ascii=False)) > MAX_PROMPT and len(choices) > 4:
        choices.pop()
    if len(json.dumps(batch, ensure_ascii=False)) > MAX_PROMPT:
        raise HTTPException(400, "原文片段较长，请分成更小的组核对")
    return batch, ranked[:len(choices)]


def scan(store, payload):
    claim = str(payload.get("claim_id") or "")
    report, _, _ = module(store).scan(store, doc=str(payload.get("doc_id") or ""),
                                      cursor=str(payload.get("cursor") or ""), selected=[claim] if claim else None)
    policy = review.read(store, review.POLICY, review.DEFAULT_POLICY)
    report["policy"] = {k: policy[k] for k in ("mode", "types", "version") if k in policy}
    return report


def _published(store, body):
    ids = body.get("items")
    if (not isinstance(ids, list) or not 1 <= len(ids) <= MAX_GROUP
            or any(not isinstance(r, dict) or not isinstance(r.get("id"), str) for r in ids)):
        raise HTTPException(400, "请选择同组的 1–12 条测量")
    report, claims, records = module(store).scan(store, selected=[r["id"] for r in ids])
    items = report["items"]
    versions = {r["id"]: r.get("version") for r in ids}
    if len(items) != len(ids) or any(r["blocked"] or versions.get(r["id"]) != r["version"] for r in items):
        raise HTTPException(409, "记录或来源已变更，请刷新列表")
    if len({r["group"] for r in items}) != 1:
        raise HTTPException(400, "仅支持同一来源和对象")
    return items, report["options"].get(items[0]["doc_id"], []), records, {c["claim_id"]: c for c in claims}


def _pending(store, p, ids):
    rr = module(store)
    selected = rr.review.select(p, ids)
    claims = {cid: c for cid, (_, c) in selected.items()}
    records = EvidenceStore.get_many({eid for c in claims.values() for eid in c.get("evidence_ids", [])},
                                     workdir=str(store.workdir))
    items = []
    for cid, claim in claims.items():
        scope = claim["scope"]
        doc = scope.get("source_doc_id")
        problem = rr.provenance.review_problem(claim, records, rr.provenance.claim_snapshot(p, claim))
        if problem or len(claim["evidence_ids"]) != 1 or not doc or doc not in p["trigger_doc_ids"]:
            raise HTTPException(409, problem or "缺少同篇原文")
        eid = claim["evidence_ids"][0]
        if problem := rr.source_problem(claim, records[eid]):
            raise HTTPException(409, problem)
        item = {"id": cid, "version": p["proposal_hash"], "doc_id": doc, "label": scope.get("entity_name") or "",
                "evidence_id": eid, "pending": bool(scope.get("attribution_pending")),
                "issue": rr.m.current_issue(claim, records), "fields": rr.editable(scope),
                "anchor": rr.provenance.locate(claim, records[eid])}
        if not item["issue"] and not item["pending"]:
            raise HTTPException(400, "该测量已匹配")
        items.append(item)
    if len({(i["label"], i["doc_id"]) for i in items}) != 1 or (len(items) > 1 and not items[0]["label"]):
        raise HTTPException(400, "请选择同一篇论文中相同对象的测量")
    options = rr.review.candidates(store, p, doc_id=items[0]["doc_id"])["options"]
    return items, options, records, claims


def _answer(rr, raw, ranked, items, records, claims):
    index = raw.get("index") if isinstance(raw, dict) else None
    if (type(index) is not int or not -1 <= index < len(ranked)
            or not isinstance(raw.get("reason"), str) or not raw["reason"].strip()):
        raise HTTPException(502, "Agent 未给出可核对的理由或有效候选，请手动核对")
    edits, rejected, seen = {}, {}, set()
    proposed = raw.get("corrections")
    for candidate in (proposed if isinstance(proposed, list) else [])[:MAX_GROUP]:
        if not isinstance(candidate, dict):
            continue
        n = candidate.get("id")
        if type(n) is not int or not 0 <= n < len(items) or not items[n]["issue"]:
            continue
        row = items[n]
        if n in seen:
            edits.pop(row["id"], None)
            rejected[row["id"]] = "同一条记录返回了多个订正版本"
            continue
        seen.add(n)
        scope = deepcopy(claims[row["id"]]["scope"])
        scope["verification_issue"] = row["issue"]
        edit = {k: v for k, v in candidate.items() if k != "id"}
        try:
            rr.review.check_correction(scope, edit, records[row["evidence_id"]], automatic=True)
        except rr.WikiValidationError as exc:
            rejected[row["id"]] = str(exc)[:160]
            continue
        except (ValueError, TypeError, KeyError, IndexError):
            rejected[row["id"]] = "订正字段不完整"
            continue
        edits[row["id"]] = edit
    return {"index": index, "reason": raw["reason"].strip()[:300], "corrections": edits,
            "rejected": rejected, "tokens": raw.get("_tokens", 0)}


def _named_in_sources(rr, rows, options, choice, batch):
    """Non-model signal for grouping review previews, never an automatic verdict."""
    if not choice or not choice.get("same_paper") or len(options) >= 120:
        return False
    for row, measurement in zip(rows, batch["measurements"]):
        if row["issue"] or not row["pending"] or not row["anchor"].get("quote_match"):
            return False
        source = batch["sources"][measurement["source"]]
        lines = (measurement["quote"], measurement["header"], source.get("caption", ""))
        matched = [option for option in options if any(
            len(rr.m.text(label)) >= 2 and rr.m.mentions(label, line)
            for label in [option["title"], *option["aliases"]] for line in lines)]
        if matched != [choice]:
            return False
    return True


def _printed_edits(rr, rows, records, claims, result):
    """Use the original numbers and a unique, literal inflection; still require a new vote."""
    edits = dict(result["corrections"])
    for row in rows:
        cid = row["id"]
        if not row["issue"] or cid in edits or row["anchor"].get("table_id"):
            continue
        fields = row["fields"]
        metric = rr.m.printed_metric(fields["metric"], fields["quote"])
        if not metric:
            continue
        scope = deepcopy(claims[cid]["scope"])
        scope["verification_issue"] = row["issue"]
        edit = {**fields, "metric": metric}
        try:
            rr.review.check_correction(scope, edit, records[row["evidence_id"]], automatic=True)
        except (rr.WikiValidationError, ValueError, TypeError, KeyError, IndexError):
            continue
        edits[cid] = edit
    return edits


def _bound_rows(rr, rows, options, choice, records, claims, edits):
    """A suggestion is actionable only with independent, row-specific subject evidence."""
    if not choice or not choice.get("same_paper") or len(options) >= 120:
        return []

    def labels(option):
        return [option["title"], *(option.get("aliases") or [])]

    bound = []
    for row in rows:
        key = row["id"]
        if not row["pending"] or (row["issue"] and key not in edits):
            continue
        scope = deepcopy(claims[key]["scope"])
        record = records[row["evidence_id"]]
        if key in edits:
            scope["verification_issue"] = row["issue"]
            rr.review.check_correction(scope, edits[key], record, automatic=True)
        anchor = rr.provenance.locate({"scope": scope}, record)
        if not anchor.get("quote_match") or anchor.get("issue"):
            continue
        name = rr.m.text(scope.get("entity_name"))
        if len(name) < 2:
            continue
        matches = [o for o in options if any(rr.m.text(v) == name for v in labels(o))]
        if matches != [choice] or scope.get("reviewed_edit"):
            continue
        # An unbound type is a suggestion, not an existing page identity.
        # To correct that suggestion require an exact canonical title (not
        # just an alias), a unique same-paper candidate and no previous owner.
        if (scope.get("entity_type") not in (None, "", choice["page_type"])
                and ((scope.get("entity") or {}).get("canonical_key") or scope.get("attribution_basis")
                     or name != rr.m.text(choice["title"]))):
            continue
        lines = ([anchor["row"][0], anchor["header"]] if anchor.get("column_index")
                 else [scope.get("source_quote")])
        if not any(rr.m.mentions(name, line) for line in lines):
            continue
        competing = [o for o in options if o != choice and o["page_type"] == choice["page_type"]
                     and any(rr.m.mentions(v, line) for v in labels(o) for line in lines)]
        if not competing or (not anchor.get("table_id") and rr.m.parallel_reading(scope)):
            bound.append(key)
    return bound


async def suggest(store, library, body, *, proposal=None):
    rr = module(store)

    def prepare():
        if review.read(store, review.POLICY, review.DEFAULT_POLICY)["mode"] == "manual":
            raise HTTPException(403, "当前工作区仅允许人工审核")
        if proposal:
            return _pending(store, proposal, body.get("change_ids"))
        return _published(store, body)

    items, options, records, claims = await asyncio.to_thread(prepare)
    if len(items) > MAX_GROUP:
        raise HTTPException(400, "请分批核对，每次最多 12 条")
    if not options and not any(r["issue"] for r in items):
        return {"reason": "同篇论文中还没有候选实体，请搜索已有条目或新建。", "calls": 0}
    batch, ranked = await asyncio.to_thread(packet, store, library, items, options, records)
    model = await asyncio.to_thread(_model, store)
    # Cache is scoped by workspace DB, model, source versions, exact compact
    # inputs and candidate identities. Never resurrect a stale page target.
    key = CACHE + _key([model, batch, [r["version"] for r in items], ranked,
                        sorted((k, r.source_version) for k, r in records.items())])
    lock_id = str(store.workdir), key
    if lock_id in ACTIVE:
        raise HTTPException(409, "这一组正在核验，请稍后查看")
    ACTIVE.add(lock_id)
    try:
        result = await asyncio.to_thread(_cached, store, key)
        cached = bool(result)
        if not result:
            try:
                async with asyncio.timeout(55):
                    async with review.LIMIT:
                        answer = await review.judge(store, batch, attribution=True)
            except Exception as exc:
                raise HTTPException(503, "Agent 暂时无法给出建议，可手动选择或稍后重试。") from exc
            result = _answer(rr, answer, ranked, items, records, claims)
        if proposal:
            await asyncio.to_thread(review.load, store, proposal["proposal_id"], proposal["proposal_hash"],
                                    internal=proposal.get("status")=="rechecking")
        latest, choices, current, _ = await asyncio.to_thread(prepare)
        if (items != latest or choices != options or
                {k: r.source_version for k, r in current.items()} != {k: r.source_version for k, r in records.items()}):
            raise HTTPException(409, "候选、来源或页面已更新，请刷新后重试")
        if not cached:
            await asyncio.to_thread(_remember, store, key, result)
        context = [{k: s[k] for k in ("page", "caption", "notes", "headers", "nearby") if s.get(k)}
                   for s in batch["sources"]]
        choice = ranked[result["index"]] if result["index"] >= 0 else None
        edits = _printed_edits(rr, items, current, claims, result) if proposal else result["corrections"]
        return {"reason": result["reason"], "option": choice,
                "named_in_sources": _named_in_sources(rr, items, options, choice, batch),
                "bound_rows": _bound_rows(rr, items, options, choice, current, claims, edits)
                              if proposal else [],
                "rejected": {k: v for k, v in result.get("rejected", {}).items() if k not in edits},
                "context": context,
                "corrections": edits, "cached": cached, "calls": int(not cached),
                "tokens": 0 if cached else result["tokens"]}
    finally:
        ACTIVE.discard(lock_id)
