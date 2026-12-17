"""Identity decisions are about a page, not votes on every claim it contains."""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from copy import deepcopy
import json

from . import source_review


def _brief(page):
    return {k: page[k] for k in (
        "canonical_key", "page_id", "revision", "page_type", "title", "aliases", "source_doc_ids",
    ) if k in page} | {"summary": str(page.get("summary") or "")[:300]}


def find(store, p, db=None):
    if p.get("trigger_kind") not in ("paper_ingest", "paper_extraction") or p["status"] not in {"pending_review","rechecking"}:
        return []
    if db is None:
        with closing(store._connect()) as db:
            return find(store, p, db)
    drafts, names, candidates = {}, defaultdict(set), defaultdict(dict)
    for op in p["operations"]:
        page = op.get("page") or {}
        if not page.get("canonical_key") or page.get("page_type") in {None, "reading", "paper"}:
            continue
        key = page["canonical_key"]
        drafts[key] = op
        if not op.get("before"):
            for term in store._duplicate_terms({**page, "aliases": page.get("aliases") or []}):
                names[page["page_type"], term].add(key)
    if not names:
        return []

    def compare(other):
        key = other["canonical_key"]
        for term in sorted(store._duplicate_terms({**other, "aliases": other.get("aliases") or []})):
            for current in names.get((other["page_type"], term), ()):
                if current == key and not other.get("page_id"):
                    continue
                page = drafts[current]["page"]
                match = candidates[current].setdefault(key, {
                    **_brief(other), "matches": [], "exact_key": current == key,
                    "same_name": bool(store._duplicate_terms({"title": page["title"], "aliases": []})
                                      & store._duplicate_terms({"title": other["title"], "aliases": []})),
                })
                match["matches"].append(term)

    for op in drafts.values():
        compare(op["page"])
    types = sorted({kind for kind, _ in names})
    for row in db.execute(
        "SELECT canonical_key,page_id,title,aliases_json,revision,page_type,substr(summary,1,300) summary,"
        "source_doc_ids_json FROM pages WHERE status='canonical' AND page_type IN "
        "(SELECT value FROM json_each(?)) ORDER BY page_id", (json.dumps(types),)
    ):
        if row["canonical_key"] in drafts and drafts[row["canonical_key"]].get("before"):
            continue
        compare({**row, "aliases": json.loads(row["aliases_json"]), "source_doc_ids": json.loads(row["source_doc_ids_json"])})
    issues = []
    for key, matches in candidates.items():
        op = drafts[key]
        options = sorted(matches.values(), key=lambda x: (not x["exact_key"], not x["same_name"], x["canonical_key"]))
        fingerprint = source_review._hash([_brief(op["page"]), options])
        if op.get("independent_of") == fingerprint:
            continue
        issues.append({"key": key, "title": op["page"]["title"], "fingerprint": fingerprint,
                       "options": options[:20], "count": len(options)})
    return issues


def _update_refs(ops, old, new):
    if old == new:
        return
    for op in ops:
        preserved = {c["claim_id"] for c in (op.get("before") or {}).get("claims", [])}
        for c in source_review._claims(op):
            if c["claim_id"] in preserved:
                continue
            scope = c.get("scope") or {}
            if scope.get("target_canonical_key") == old:
                scope["target_canonical_key"] = new
            if isinstance(scope.get("entity"), dict) and scope["entity"].get("canonical_key") == old:
                scope["entity"]["canonical_key"] = new
            if scope.get("protein_key") == old:
                scope["protein_key"] = new


def decide(store, db, p, issue, choice):
    from .store import WikiConflictError, WikiValidationError

    ops = p["operations"]
    key = issue["key"]
    by_key = {op["page"]["canonical_key"]: op for op in ops}
    current = by_key[key]
    if choice == "independent":
        if any(o["exact_key"] for o in issue["options"]):
            raise WikiConflictError("相同的条目标识已经存在，请改为合并到已有条目")
        current["independent_of"] = issue["fingerprint"]
        # A pair of homonyms is one decision. Do not confirm the reverse
        # direction again, or dismiss unrelated third candidates.
        for other in find(store, p, db):
            if (other["count"] == 1 and other["options"][0]["canonical_key"] == key
                    and any(o["canonical_key"] == other["key"] for o in issue["options"])):
                by_key[other["key"]]["independent_of"] = other["fingerprint"]
        return
    option = next((o for o in issue["options"] if o["canonical_key"] == choice), None)
    if not option:
        raise WikiValidationError("目标不属于这次身份核对的候选")
    if {key, choice} & source_review.conflict_keys(p):
        raise WikiConflictError("请先解决这两个条目的来源分歧")
    target = by_key.get(choice) if key != choice else None
    if not target:
        before = store._page_in_connection(db, option["page_id"])
        if not before or before["revision"] != option["revision"] or before["status"] != "canonical":
            raise WikiConflictError("已有条目已变化，请刷新")
        target = {"type": "upsert_page", "before": before, "page": deepcopy(before)}
        ops.insert(ops.index(current), target)
    ops.remove(current)
    page = target["page"]
    if current["page"].get("_sync_relations"):
        page["_sync_relations"] = True
    existing = {c["claim_id"]: c for c in source_review._claims(target)}
    meanings = {source_review._meaning(c): c for c in existing.values()}
    saved = {c["claim_id"] for c in (target.get("before") or {}).get("claims", [])}
    for claim in source_review._claims(current):
        meaning = source_review._meaning(claim)
        if (prior := meanings.get(meaning)) is not None:
            versions = ({link["evidence_id"]: link.get("source_version") for link in prior.get("evidence_links", [])}
                        if prior["claim_id"] in saved else source_review.provenance.claim_snapshot(p, prior) or {})
            if not source_review._snapshot_matches(p, claim, versions):
                raise WikiConflictError("同一结论的来源版本不同，请先核对来源")
            meta = p.get("validation", {}).get("remainder")
            if meta and prior["claim_id"] in saved and claim["claim_id"] in meta["mapping"]:
                # An identical *published* claim is resolved, not a fresh write.
                meta.setdefault("present", []).append(meta["mapping"][claim["claim_id"]])
            continue
        if claim["claim_id"] in existing:
            raise WikiConflictError("两个条目内的同一结论内容不同，请先核对来源")
        page.setdefault("claims", []).append(claim)
        meanings[meaning] = claim
        existing[claim["claim_id"]] = claim
    page["source_doc_ids"] = list(dict.fromkeys([
        *page.get("source_doc_ids", []), *current["page"].get("source_doc_ids", []),
    ]))
    _update_refs(ops, key, choice)
    source_review._refresh(store, target)
    if target.get("before") and source_review._without_changes(target):
        ops.remove(target)


def _record_revision(store, db, p, actor, event):
    """Close a fully redundant draft without writing a page or faking an approval."""
    from .store import utc_now

    pid = p["proposal_id"]
    if p["operations"]:
        return source_review._replace(store, db, p, [pid], actor, event)
    if p["validation"].get("remainder"):
        from . import review_remainder
        review_remainder.already_present(store, db, p, actor)
    now = utc_now()
    db.execute("UPDATE proposals SET status='superseded',reviewed_by=?,review_comment=?,"
               "reviewed_at=?,updated_at=? WHERE proposal_id=? AND status IN ('pending_review','rechecking')",
               (actor, "已有条目已包含相同内容，无需重复入库", now, now, pid))
    store._event(db, "review_already_present", actor, proposal_id=pid)
    return ""


def resolve(store, pid, *, actor, expected_hash, key, fingerprint, choice):
    from .store import WikiConflictError

    with store._transaction() as db:
        p = source_review._find(db, store, pid)
        if not p or p["status"] != "pending_review" or p["proposal_hash"] != expected_hash:
            raise WikiConflictError("提案已变化，请刷新")
        issue = next((i for i in find(store, p, db) if i["key"] == key and i["fingerprint"] == fingerprint), None)
        if not issue:
            raise WikiConflictError("候选已更新，请重新核对")
        decide(store, db, p, issue, choice)
        child = _record_revision(store, db, p, actor, "review_identity_resolved")
        store._event(db, "review_identity_choice", actor, proposal_id=child or pid, payload={"key": key, "choice": choice})
    for current in filter(None, (child, pid)):
        store._materialize_proposal(store.get_proposal(current))
    return {"proposal_id": child, "unchanged": not child}


def process(store, pid, *, actor, expected_hash, policy, fixes):
    """Apply only server-verified fixes to one new pending version, or none."""
    from . import measurement_review
    from .store import WikiConflictError, WikiValidationError

    with store._transaction() as db:
        p = source_review._find(db, store, pid)
        if not p or p["status"] not in {"pending_review", "rechecking"} or p["proposal_hash"] != expected_hash:
            raise WikiConflictError("提案已变化，未写入自动修订")
        current = db.execute("SELECT value FROM meta WHERE key='review:policy:v1'").fetchone()
        if (current and json.loads(current["value"]) != policy) or policy.get("mode") == "manual":
            raise WikiConflictError("工作区审核授权已变化")
        issues = {item["key"]: item for item in find(store, p, db)}
        blocked = issues.keys()
        held = {group["current"]["claim_id"] for group in source_review._info(p).get("conflicts", [])}
        p_original = [op["page"]["canonical_key"] for op in p["operations"]]
        applied = []
        version_choices = {}
        verified = {}
        if any(fix["kind"] == "version" for fix in fixes):
            # Re-read the immutable source snapshots and recheck just once per transaction.
            hydrated = dict(p)
            source_review.detail(store, db, hydrated)
            verified = source_review.verified_versions(store, hydrated)
        for fix in fixes:
            trial = deepcopy(p)
            try:
                if fix["kind"] == "version":
                    # Only a unique version verified against the original cell.
                    # Re-evaluate support now, after waiting for any model calls.
                    group = next((g for g in source_review._info(trial).get("conflicts", [])
                                  if g["id"] == fix["group"]), None)
                    if not group or verified.get(group["id"]) != fix["choice"]:
                        continue
                    from .review_remainder import map_choice
                    map_choice(trial, group, fix["choice"])
                    source_review.apply_choices(store, db, trial, {group["id"]: fix["choice"]})
                    version_choices[group["id"]] = fix["choice"]
                elif fix["kind"] == "excerpt":
                    from .review_sources import complete_excerpt
                    op, claim = source_review._claim_at(trial["operations"], fix)
                    if (not claim or fix["key"] in blocked or fix["claim_id"] in held
                            or any(c["claim_id"] == fix["claim_id"]
                                   for c in (op.get("before") or {}).get("claims", []))):
                        continue
                    old = claim["statement"]
                    if old in (op["page"].get("summary") or "") or (
                            op.get("before") and not op.get("generated_content")
                            and old in (op["page"].get("content") or "")):
                        continue
                    complete_excerpt(store, trial, claim, fix["completion"], actor)
                    source_review._refresh(store, op)
                elif fix["kind"] == "identity":
                    issue = issues.get(fix["key"])
                    if not issue or fix["fingerprint"] != issue["fingerprint"]:
                        continue
                    decide(store, db, trial, issue, fix["choice"])
                else:
                    changes = {c["claim_id"]: (cid, i) for cid, (i, c) in measurement_review.entries(trial)}
                    if fix["claim_id"] not in changes or fix["claim_id"] in held:
                        continue
                    cid, index = changes[fix["claim_id"]]
                    if trial["operations"][index]["page"]["canonical_key"] in blocked:
                        continue
                    target = fix.get("target")
                    if target and "operation_index" in target:
                        key = p_original[target["operation_index"]]
                        dest = next((i for i, op in enumerate(trial["operations"])
                                     if op["page"]["canonical_key"] == key), None)
                        if key in blocked or dest is None:
                            continue
                        target = {"operation_index": dest}
                    measurement_review.revise(store, db, trial, [cid], target, "wiki_reviewer:" + actor,
                                              correction=fix.get("correction"), automatic=True)
            except (WikiConflictError, WikiValidationError):
                continue
            applied.append(fix["kind"])
            p = trial
        if not applied:
            return {"proposal_id": pid, "applied": []}
        child = _record_revision(store, db, p, actor, "review_agent_processed")
        store._event(db, "agent_review_changes", actor, proposal_id=child or pid,
                     payload={"applied": applied, "versions": version_choices})
    for current in filter(None, (child, pid)):
        store._materialize_proposal(store.get_proposal(current))
    return {"proposal_id": child, "unchanged": not child, "applied": applied}
