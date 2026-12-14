"""Reconcile published, machine-extracted measurements without copying their sources.

A preview is an optimistic read, not a persisted second copy of the Wiki. The
write replays every decision against live revisions under the publication lock.
"""
from __future__ import annotations

from contextlib import ExitStack, closing
import json
import uuid

from tcode_agent.evidence import EvidenceStore

from . import measurements as m, measurement_review as review, provenance
from .store import WikiConflictError, WikiValidationError, _digest, _json, utc_now

KIND = "measurement_repair"
ORIGIN = "configured_entity_extraction"
MAX_BATCH = 100


def _problem(claim, records):
    ids = claim["evidence_ids"]
    if len(ids) != 1 or ids[0] not in records:
        return "缺少唯一证据，请先检查来源"
    if any(link["relation"] == "contradicts" for link in claim["evidence_links"]):
        return "有相反证据，请先核对结论"
    return provenance.review_problem(claim, records, None) or source_problem(claim, records[ids[0]])


def source_problem(claim, record):
    """A scoped model request must never pick up a different paper or passage."""
    scope = claim.get("scope") or {}
    chunk = record.metadata.get("paper_chunk") or {}
    doc = record.metadata.get("paper_doc_id") or (record.artifact_refs or {}).get("doc_id")
    if not doc or doc != scope.get("source_doc_id"):
        return "测量与证据的论文不一致，请先检查来源"
    if (not isinstance(chunk, dict) or not chunk.get("chunk_id")
            or chunk["chunk_id"] != scope.get("source_chunk_id")):
        return "测量与证据的原文位置不一致，请先检查来源"
    return ""


def editable(scope):
    metric = scope["metrics"][0]
    obs = scope["measurement"]
    return {"value": str(obs.get("raw_value", metric["value"])), "error": str(obs.get("error") or ""),
            "unit": str(metric.get("unit") or ""), "metric": str(metric["metric"]),
            "condition": str(scope.get("conditions") or ""), "quote": str(scope.get("source_quote") or "")}


def direct(scope, anchor, choices):
    """Only a unique, exact name explicitly present at the measured coordinate."""
    name = m.text(scope.get("entity_name"))
    if len(name) < 2 or not anchor.get("quote_match") or anchor.get("issue"):
        return None
    if anchor.get("table_id"):
        if not anchor.get("column_index") or anchor.get("value_part") not in {"single", None}:
            return None
        lines = [anchor["row"][0], anchor["header"]]
    else:
        lines = [scope["source_quote"]]
    if not any(m.mentions(name, text) for text in lines):
        return None
    hits = [o for o in choices if any(m.mentions(label, line)
                                     for label in [o["title"], *o["aliases"]] for line in lines)]
    if (len(hits) == 1 and hits[0]["page_type"] == scope.get("entity_type")
            and name in [m.text(label) for label in [hits[0]["title"], *hits[0]["aliases"]]]):
        return hits[0]
    return None


def _options(db, claims):
    """Collect candidates once per scan, not one pass over the Wiki per document."""
    docs = {c["scope"].get("source_doc_id") for c in claims if c["scope"].get("attribution_pending")}
    result = {doc: [] for doc in docs if doc}
    if not result:
        return result
    types = review.allowed_types(db)
    rows = db.execute("""
        SELECT p.page_id, p.page_type, p.title, p.aliases_json, p.revision, p.origin, src.value doc,
               EXISTS(SELECT 1 FROM page_user_notes n WHERE n.page_id=p.page_id AND n.content!='') has_note
        FROM pages p JOIN json_each(p.source_doc_ids_json) src
        WHERE p.status='canonical' AND p.canonical_key!=''
          AND p.page_type IN (SELECT value FROM json_each(?))
          AND src.value IN (SELECT value FROM json_each(?))
        ORDER BY p.updated_at DESC,p.page_id
    """, (_json(list(types)), _json(sorted(result))))
    for row in rows:
        bucket = result[row["doc"]]
        if len(bucket) >= 120:
            continue
        bucket.append({"title":row["title"],"page_type":row["page_type"],"type_label":types[row["page_type"]],
                       "aliases":json.loads(row["aliases_json"])[:8],"same_paper":True,
                       "pristine":row["origin"] == "compiler" and not row["has_note"],
                       "target":{"page_id":row["page_id"],"revision":row["revision"]}})
    return result


def _fetch(store, db, *, selected=None, doc="", cursor="", limit=500):
    sql = """SELECT c.*,p.revision revision,p.title title,p.page_type page_type,p.origin page_origin,
                    EXISTS(SELECT 1 FROM page_user_notes n WHERE n.page_id=p.page_id AND n.content!='') has_note
               FROM claims c JOIN pages p USING(page_id)
              WHERE p.status='canonical' AND c.origin=? AND json_extract(c.scope_json,'$.schema')=?
                AND c.claim_id>?"""
    args = [ORIGIN, m.SCHEMA, cursor]
    if doc:
        sql += " AND json_extract(c.scope_json,'$.source_doc_id')=?"
        args.append(doc)
    if selected:
        sql += " AND c.claim_id IN (SELECT value FROM json_each(?))"
        args.append(_json(selected))
    raw = list(db.execute(sql + " ORDER BY c.claim_id LIMIT ?", [*args, limit+1]))
    next_cursor = raw[limit-1]["claim_id"] if len(raw) > limit else ""
    raw = raw[:limit]
    claims = [store._row_claim(r) for r in raw]
    links = store._evidence_links_for_claims(db, [c["claim_id"] for c in claims])
    for claim in claims:
        claim["evidence_links"] = links.get(claim["claim_id"], [])
    records = EvidenceStore.get_many({eid for c in claims for eid in c["evidence_ids"]},
                                     workdir=str(store.workdir))
    return claims, records, next_cursor


def _row(c, records, options_by_doc):
    scope = c["scope"]
    pending = bool(scope.get("attribution_pending"))
    problem = _problem(c, records)
    eid = next(iter(c["evidence_ids"]), "")
    record = records.get(eid)
    anchor = provenance.locate(c, record) if record and not problem else {}
    live = "" if problem else m.source_issue(scope, records, c["evidence_ids"], anchors=[anchor])
    issue = live or str(scope.get("verification_issue") or "")
    if not pending and not issue:
        return None
    doc = scope.get("source_doc_id") or ""
    if not problem and (not doc or (pending and c["page_type"] != "paper")):
        problem = "缺少论文来源，或原归属不是论文页"
    legacy = not any(link.get("source_version") for link in c["evidence_links"])
    if legacy and not problem and not (
            any(link.get("source_hash") == record.content_hash and record.content_hash for link in c["evidence_links"])
            and ((record.metadata.get("asset_sha256") or {}).get(record.source_path) or record.metadata.get("source_sha256"))):
        problem = "缺少证据版本，请先恢复来源"
    try:
        fields = editable(scope)
    except (KeyError, ValueError, TypeError, IndexError, AttributeError):
        problem, fields = "原始测量结构不完整，请重新提取", {}
    target = None
    if not problem and pending:
        choices = options_by_doc(doc)
        if len(choices) < 120:
            target = direct(scope, anchor, choices)
    auto = bool(target and not legacy and not issue and not c["scope"].get("reviewed_edit")
                and c["page_origin"] == "compiler" and not c["has_note"] and target.get("pristine")
                and c["revision"] == 1 and target["target"]["revision"] == 1)
    label = str(scope.get("entity_name") or "")
    group = _digest([doc, label or c["claim_id"], scope.get("entity_type"), scope.get("source_chunk_id"),
                     pending, bool(issue), bool(problem), (target or {}).get("target"), auto])[:20]
    version = _digest([c["claim_id"], c["revision"], scope, eid, record.source_version if record else "",
                       problem, issue])
    return {"id": c["claim_id"], "version": version, "page_id": c["page_id"], "title": c["title"],
            "doc_id": doc, "label": label, "entity_type": scope.get("entity_type"), "group": group,
            "evidence_id": eid, "pending": pending, "issue": issue, "must_edit": bool(live), "blocked": problem,
            "fields": fields, "choice": target, "direct": auto, "legacy": legacy, "statement": c["statement"][:400],
            "anchor": {k: v for k, v in anchor.items() if k not in ("row", "headers")}}


def scan(store, *, doc="", cursor="", selected=None):
    with closing(store._connect()) as db:
        db.execute("BEGIN")
        claims, records, next_cursor = _fetch(store, db, selected=selected, doc=doc, cursor=cursor)
        cache = _options(db, claims)
        items = [item for c in claims if (item := _row(c, records, cache.get))]
    return {"items": items, "checked": len(claims), "cursor": next_cursor,
            "options": cache}, claims, records


def _write(store, db, pages, base, changes, actor, batch, automatic):
    # Revisions already hold the entire immutable before/after pages. The audit
    # need only carry the delta, not another copy of every unrelated claim.
    now = utc_now()
    operations, prior = [], {}
    moved = [d["id"] for d in changes if d["from"] != d["to"]]
    if moved:
        # Clear old ownership in the same transaction before any destination
        # page is written, so the normal duplicate-ID safeguard stays intact.
        db.execute("DELETE FROM claims WHERE claim_id IN (SELECT value FROM json_each(?))", (_json(moved),))
    for pid, page in pages.items():
        prior[pid] = [dict(r) for r in db.execute("SELECT * FROM entity_relations WHERE source_page_id=?", (pid,))]
        store._write_page_in_connection(db, page, actor=actor, reason=KIND + ":" + batch,
                                        origin=KIND, expected_revision=base[pid])
        delta = [d for d in changes if d["to"] == pid]
        if delta:
            operations.append({"type": "upsert_page", "page": {
                "page_id": pid, "page_type": page["page_type"], "title": page["title"],
                "claims": [c for c in page["claims"] if c["claim_id"] in {d["id"] for d in delta}]}})
    docs = sorted({d["doc_id"] for d in changes})
    digest = _digest([base, changes])
    approval = _digest([digest, actor, now])
    validation = {"repair": True, "warnings": [], "automatic": automatic, "changes": changes}
    db.execute(
        "INSERT INTO proposals(proposal_id,status,trigger_kind,trigger_doc_ids_json,base_revisions_json,"
        "operations_json,validation_json,proposal_hash,created_by,reviewed_by,created_at,updated_at,reviewed_at,"
        "applied_at,approval_hash) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (batch, "applied", KIND, _json(docs), _json(base), _json(operations), _json(validation), digest,
         actor, actor, now, now, now, now, approval))
    store._event(db, "proposal_applied", actor, proposal_id=batch, payload={
        "applied_revisions": {k: v+1 for k, v in base.items()}, "prior_relations": prior,
        "moved": moved, "approval_hash": approval})
    return {"proposal_id": batch, "approval_hash": approval, "count": len(changes), "page_ids": list(pages)}


def apply(store, decisions, *, actor, shared, automatic=False):
    """Commit exactly the previewed decisions, or none. The Agent cannot call this."""
    if (not isinstance(decisions, list) or not 1 <= len(decisions) <= MAX_BATCH
            or any(not isinstance(d, dict) or not isinstance(d.get("id"), str) for d in decisions)):
        raise WikiValidationError("每次请选择 1–100 条记录")
    by_id = {d["id"]: d for d in decisions}
    if len(decisions) != len(by_id):
        raise WikiValidationError("请勿重复处理同一条测量")
    pages, base, keep, changes = {}, {}, {}, []
    batch = "proposal-" + uuid.uuid4().hex
    with ExitStack() as guards, store._transaction() as db:
        guards.enter_context(EvidenceStore.publication_lock(workdir=str(store.workdir)))
        claims, records, _ = _fetch(store, db, selected=list(by_id))
        if len(claims) != len(decisions):
            raise WikiConflictError("原记录已变化，请刷新列表")
        choices = _options(db, claims)
        policy = db.execute("SELECT value FROM meta WHERE key='review:policy:v1'").fetchone()
        policy = json.loads(policy[0]) if policy else {}
        error = provenance.document_problem(records.values(), store.workdir)
        if error:
            raise WikiConflictError(error)

        def page(pid):
            if pid not in pages:
                p = store._page_in_connection(db, pid)
                if not p or p["status"] != "canonical" or shared(p):
                    raise WikiConflictError("页面已归档、删除或正在共享，不能批量修订")
                if not db.execute("SELECT 1 FROM revisions WHERE page_id=? AND revision=? "
                                  "AND json_extract(snapshot_json,'$.page_id')=?", (pid,p["revision"],pid)).fetchone():
                    raise WikiConflictError("缺少可撤销的历史版本，无法批量修订")
                pages[pid] = p
                base[pid] = p["revision"]
                keep[pid] = set(p["evidence_ids"]) - {eid for c in p["claims"] for eid in c["evidence_ids"]}
            return pages[pid]

        for original in claims:
            cid = original["claim_id"]
            decision = by_id[cid]
            row = _row(original, records, choices.get)
            if not row or row["blocked"] or row["version"] != decision.get("version"):
                raise WikiConflictError("记录或来源已变化，请重新核对")
            src = page(original["page_id"])
            dest = src
            claim = next(c for c in src["claims"] if c["claim_id"] == cid)
            old = claim["statement"]
            scope = claim["scope"]
            if old and (old in src["content"] or old in src["summary"]):
                raise WikiConflictError("原正文包含这条测量，需先核对正文")
            if row["pending"]:
                target = next((o for o in choices[row["doc_id"]] if o["target"] == decision.get("target")), None)
                if not target:
                    raise WikiConflictError("目标不属于同篇论文或版本已变化，请重新选择")
                dest = page(target["target"]["page_id"])
                if dest["revision"] != target["target"]["revision"] or len(dest["claims"]) >= 500:
                    raise WikiConflictError("目标版本已变化或结论数达到上限")
            elif decision.get("target") is not None:
                raise WikiValidationError("不允许改写已有主体")
            if automatic and (not row["direct"] or policy.get("mode") != "auto"
                              or policy.get("actor") != actor or not policy.get("version")
                              or dest["page_type"] not in policy.get("types", [])
                              or row["choice"]["target"] != decision.get("target")
                              or policy.get("version") != decision.get("policy_version")):
                raise WikiConflictError("只有授权类型、未编辑且原文唯一匹配的记录可以快速归属")
            if row["issue"]:
                if not isinstance(decision.get("correction"), dict):
                    raise WikiValidationError("请对照原文确认该行数值")
                scope["verification_issue"] = row["issue"]
                review.check_correction(scope, decision["correction"], records[row["evidence_id"]])
            elif decision.get("correction") is not None:
                raise WikiValidationError("请勿覆盖已核实数值")
            issue = m.source_issue(scope, records, claim["evidence_ids"])
            if issue:
                raise WikiValidationError(issue)
            if dest is not src:
                src["claims"].remove(claim)
                scope.update(attribution_pending=False, entity_type=dest["page_type"],
                             entity={"title": dest["title"], "canonical_key": dest["canonical_key"]},
                             protein_key=dest["canonical_key"] if dest["page_type"] == "protein" else "")
                scope["measurement"]["entity"] = dest["title"]
                dest["claims"].append(claim)
            if any(c["claim_id"] != cid and c["scope"].get("schema") == m.SCHEMA
                   and m.observation(c["scope"]) == m.observation(scope) for c in dest["claims"]):
                raise WikiConflictError("同一来源的测量已在目标中，请先核对重复记录")
            scope["reviewed_edit"] = {"actor": actor, "parent": batch, "original": old,
                                      "method": "direct" if automatic else "confirmed"}
            for link in claim["evidence_links"]:
                link.update(source_version=records[link["evidence_id"]].source_version, verified_at=utc_now())
            claim["statement"] = review.statement(scope)
            changes.append({"id": cid, "from": src["page_id"], "to": dest["page_id"],
                            "doc_id": row["doc_id"], "before": old, "after": claim["statement"]})
        for pid, p in pages.items():
            p["evidence_ids"] = sorted(keep[pid] | {e for c in p["claims"] for e in c["evidence_ids"]})
        result = _write(store, db, pages, base, changes, actor, batch, automatic)

    for pid in pages:
        store._materialize_page(store.get_page(pid))
    store._materialize_proposal(store.get_proposal(batch))
    store._materialize_indexes()
    return result
