"""One pending review per identified source and publication policy.

The input proposals are immutable snapshots. A merge stages a new review, never
writes a page, and never refreshes evidence versions on behalf of a reviewer.
"""
from __future__ import annotations

import hashlib
from collections import Counter, defaultdict
import json
from pathlib import PurePosixPath
import re
import uuid

from . import measurements, provenance
from .review import build_review_model


def _hash(value):
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def external_identity(meta):
    """Use the original workspace path, not the display title or excerpt path."""
    kind = meta.get("kind")
    if kind == "file":
        path = str(meta.get("original_path") or meta.get("path") or "")
        if path:
            return "file", str(PurePosixPath(path))
        if meta.get("sha256"):
            return "file", "sha256:" + meta["sha256"]
    if kind == "web" and meta.get("url"):
        return kind, meta["url"]
    if kind == "database" and (meta.get("identifier") or meta.get("url")):
        return kind, (meta.get("database", ""), meta.get("identifier", ""), meta.get("url", ""))
    return None


def describe(kind, docs, ops, *, mode="", source=None):
    if not ops or any(op.get("type") != "upsert_page" or not op["page"].get("canonical_key") for op in ops):
        return {}
    if kind in {"paper_ingest", "paper_extraction"} and len(docs) == 1:
        source = ("document", docs[0])
        mode = mode or ("import" if kind == "paper_extraction" else "full")
    elif kind == "conversation_correction":
        if not source:
            # Never use the first claim on an existing page: it can come from
            # an entirely different document than this change.
            claims = [c for op in ops for c in op["page"].get("claims", [])
                      if c.get("claim_id") == op.get("corrected_claim_id")]
            if len(claims) != 1:
                return {}
            scope = claims[0].get("scope") or {}
            source = external_identity(scope.get("external_source") or {})
            if not source and len(docs) == 1 and scope.get("source_kind") != "answer_references":
                source = ("document", docs[0])
        if not source:
            return {}
        mode = source[0]
    else:
        return {}
    return {"key": _hash([kind, source]), "kind": source[0], "mode": mode}


def reference_source(records):
    sources = []
    for record in records.values():
        if record.source_type == "paper":
            doc = record.metadata.get("paper_doc_id") or (record.artifact_refs or {}).get("doc_id")
            source = ("document", doc) if doc else None
        else:
            source = external_identity(record.metadata.get("external_source") or {})
        if not source:
            return None
        sources.append(source)
    return sources[0] if sources and all(s == sources[0] for s in sources) else None


def _info(proposal):
    return proposal["validation"].get("source_review", {})


def _claims(op):
    return (op.get("page") or {}).get("claims") or []


def _batch(p):
    return {"proposal_id": p["proposal_id"], "mode": _info(p)["mode"], "created_at": p["created_at"]}


def _batches(p):
    return _info(p).get("batches") or [_batch(p)]


def _cell(claim):
    scope = claim.get("scope") or {}
    anchors = scope.get("provenance") or []
    if not (scope.get("metrics") and isinstance(anchors, list) and anchors and isinstance(anchors[0], dict)):
        return None
    a = anchors[0]
    if not (a.get("table_id") and scope.get("source_doc_id")
            and a.get("row_index") is not None and a.get("column_index") is not None):
        return None
    return (scope["source_doc_id"], scope.get("source_chunk_id"), a.get("page"), a["table_id"],
            a["row_index"], a["column_index"])


def _external(c):
    return (c.get("scope") or {}).get("external_source") or {}


def _meaning(c):
    """Ignore generated claim IDs, capture timestamps and link verification times."""
    scope = dict(c.get("scope") or {})
    meta = scope.pop("external_source", None)
    if meta:
        scope["source"] = [external_identity(meta), meta.get("range"), meta.get("quote"), meta.get("sha256")]
    links = {link["evidence_id"]: link.get("relation", "supports") for link in c.get("evidence_links", [])
             if link.get("evidence_id")}
    evidence = sorted((eid, links.get(eid, "supports")) for eid in c.get("evidence_ids", []))
    return _hash([" ".join(c["statement"].split()), scope, evidence, c.get("support_status") or "manual_unverified"])


def _locator(c):
    meta = _external(c)
    if meta.get("kind") == "file" and meta.get("range"):
        return (meta["range"], (c.get("scope") or {}).get("entity_section"))
    return None


def _pointer(key, c):
    return {"key": key, "claim_id": c["claim_id"]}


def _observation(c):
    return measurements.identity(c.get("scope") or {})


def _compatible(prior, incoming):
    """A nonempty detail can refine a missing one; two different values cannot."""
    a, b = _observation(prior), _observation(incoming)
    if len(a) != 17 or len(b) != 17:
        return a == b
    # identity normalizes a raw measurement. Also compare the stored number
    # (used by queries) and the link semantics; neither can be silently lost.
    def values(c):
        return ([m.get("value") for m in c["scope"]["metrics"]],
                {link["evidence_id"]: link.get("relation") for link in c.get("evidence_links", [])})
    if values(prior) != values(incoming):
        return False
    return all(x == y or (i in (11, 14) and (not x or not y))
               for i, (x, y) in enumerate(zip(a, b)) if i != 6)


def _claim_at(ops, pointer):
    for op in ops:
        if (op.get("page") or {}).get("canonical_key") == pointer["key"]:
            for c in _claims(op):
                if c["claim_id"] == pointer["claim_id"]:
                    return op, c
    return None, None


class _Index:
    """Only match across batches, never assume one observation per cell."""

    def __init__(self):
        self.ids = {}
        self.meanings = {}
        self.cells = defaultdict(list)
        self.files = defaultdict(list)

    def add(self, key, claim):
        pair = (key, claim)
        self.ids[claim["claim_id"]] = pair
        self.meanings[key, _meaning(claim)] = pair
        if cell := _cell(claim):
            self.cells[cell].append(pair)
        if locator := _locator(claim):
            self.files[key, locator].append(pair)

    def match(self, key, c, singular):
        same = self.ids.get(c["claim_id"]) or self.meanings.get((key, _meaning(c)))
        if same:
            return same
        cell = _cell(c)
        if cell:
            choices = self.cells.get(cell, [])
            # A header can describe a main reading and a separate reading
            # in parentheses. Never collapse them merely because each pass
            # returned one value. Unknown historical parts remain ambiguous.
            part = c["scope"]["provenance"][0].get("value_part")
            if part in ("primary", "parenthetical"):
                choices = [(k, other) for k, other in choices
                           if other["scope"]["provenance"][0].get("value_part") in (None, part)]
            exact = [(k, other) for k, other in choices if _observation(c) == _observation(other)]
            if len(exact) == 1:
                return exact[0]
            if singular and len(choices) == 1:
                return choices[0]
            # Several values can legitimately share a table coordinate.
            matches = [(k, other) for k, other in choices if _observation(other)[8:11] == _observation(c)[8:11]]
            if len(matches) == 1:
                return matches[0]
        locator = _locator(c)
        if locator:
            options = self.files.get((key, locator), [])
            if len(options) == 1 and singular:
                other = _external(options[0][1])
                if other.get("sha256") != _external(c).get("sha256") or other.get("quote") != _external(c).get("quote"):
                    return options[0]
        return None


def _duplicate(old_key, old, new_key, new):
    if old_key == new_key and _meaning(old) == _meaning(new):
        return True
    if not _cell(new) or _cell(new) != _cell(old) or set(old["evidence_ids"]) != set(new["evidence_ids"]):
        return False
    # A less precise, unassigned rerun is not a new decision about the owner.
    previous = old["scope"]
    current = new["scope"]
    if old_key != new_key and not (current.get("attribution_pending") and not previous.get("attribution_pending")):
        return False
    return _compatible(old, new) and not any(
        new_value and not old_value for old_value, new_value in zip(_observation(old), _observation(new))
    )


def _changes(ops):
    model = build_review_model(ops)
    for op, item in zip(ops, model["operations"]):
        for change in item["claim_changes"]:
            if change["after"]:
                yield op, change["after"]


def _find(db, store, pid):
    return store._row_proposal(db.execute("SELECT * FROM proposals WHERE proposal_id=?", (pid,)).fetchone())


def _snapshot_matches(p, c, versions):
    snapshot = provenance.claim_snapshot(p, c) or {}
    return all(eid not in versions or versions[eid] == snapshot.get(eid) for eid in c.get("evidence_ids", []))


def _copy_versions(base, source, c):
    versions = base["validation"].setdefault("evidence_snapshot", {})
    original = provenance.claim_snapshot(source, c) or {}
    exact = {eid: original.get(eid, "") for eid in c.get("evidence_ids", [])}
    for eid, version in exact.items():
        versions.setdefault(eid, version)
    if any(versions[eid] != value for eid, value in exact.items()):
        base["validation"].setdefault("claim_snapshots", {})[c["claim_id"]] = exact
    else:
        base["validation"].get("claim_snapshots", {}).pop(c["claim_id"], None)


def _known_claims(store, db, pairs):
    ids = {eid for _, c in pairs for eid in c.get("evidence_ids", [])}
    index = _Index()
    versions = {}
    if not ids:
        return index, versions
    rows = db.execute(
        "SELECT c.*,p.canonical_key FROM claims c JOIN pages p ON p.page_id=c.page_id "
        "WHERE p.status='canonical' AND c.claim_id IN (SELECT claim_id FROM claim_evidence "
        "WHERE evidence_id IN (SELECT value FROM json_each(?)))", (json.dumps(sorted(ids)),)
    ).fetchall()
    links = store._evidence_links_for_claims(db, [r["claim_id"] for r in rows])
    for row in rows:
        claim = store._row_claim(row)
        claim["evidence_links"] = links.get(claim["claim_id"], [])
        versions[claim["claim_id"]] = {link["evidence_id"]: link.get("source_version") for link in claim["evidence_links"]}
        index.add(row["canonical_key"], claim)
    return index, versions


def _refresh(store, op):
    """Never copy the body/evidence of an entire supplement into a partial page."""
    page = op["page"]
    before = op.get("before") or {}
    if op.get("corrected_claim_id"):
        return
    page["evidence_ids"] = list(dict.fromkeys([
        *before.get("evidence_ids", []), *(eid for c in _claims(op) for eid in c.get("evidence_ids", []))
    ]))
    if op.get("generated_content") or not before:
        page["content"] = store._default_content(page.get("summary", ""), _claims(op))
        op["generated_content"] = True


def _add(store, ops, incoming, claim):
    """Add one delta; never replace a page snapshot or re-apply its baseline."""
    page = incoming["page"]
    key = page["canonical_key"]
    dest = next((op for op in ops if op["page"]["canonical_key"] == key), None)
    if dest is None:
        before = incoming.get("before") or {}
        dest = {**incoming, "page": {**page, "claims": list(before.get("claims", []))}}
        ops.append(dest)
    if page.get("_sync_relations"):
        dest["page"]["_sync_relations"] = True
    claims = dest["page"].setdefault("claims", [])
    for i, existing in enumerate(claims):
        if existing["claim_id"] == claim["claim_id"]:
            claims[i] = claim
            break
    else:
        claims.append(claim)
    _refresh(store, dest)


def _without_changes(op):
    if op.get("before"):
        review = build_review_model([op])["operations"][0]
        return not review["claim_changes"] and not review["page_fields_changed"]
    return not _claims(op)


def _candidate(p, key, c):
    return {**_pointer(key, c), "proposal_id": p["proposal_id"]}


def _add_conflict(info, old_key, old, p, key, c):
    current = _pointer(old_key, old)
    conflicts = info.setdefault("conflicts", [])
    group = next((x for x in conflicts if x["current"] == current), None)
    if group is None:
        group = {"id": _hash(current)[:24], "current": current, "alternatives": []}
        conflicts.append(group)
    versions = provenance.claim_snapshot(p, c) or {}
    digest = _hash([key, _meaning(c), [versions.get(eid) for eid in c.get("evidence_ids", [])]])
    if not any(option["digest"] == digest for option in group["alternatives"]):
        group["alternatives"].append({**_candidate(p, key, c), "digest": digest})


def conflict_keys(p):
    return {entry["current"]["key"] for entry in _info(p).get("conflicts", [])}


def conflict_claims(p):
    return {entry["current"]["claim_id"] for entry in _info(p).get("conflicts", [])}


def _option(store, db, cache, ref):
    pid = ref["proposal_id"]
    if pid not in cache:
        cache[pid] = _find(db, store, pid)
    other = cache[pid]
    op, c = _claim_at(other["operations"], ref) if other else (None, None)
    return other, op, c


def summary(p):
    info = _info(p)
    if not info:
        return {}
    title = next((op["page"]["title"] for op in p["operations"]
                  if (op.get("page") or {}).get("canonical_key") == "paper:" + next(iter(p["trigger_doc_ids"]), "")), "")
    path = ""
    if info["kind"] in {"file", "web", "database"}:
        source = next((_external(c) for _, c in _changes(p["operations"]) if _external(c)), {})
        title = source.get("title", "")
        path = source.get("original_path", "")
        if path == source.get("path"):
            path = ""
    return {"kind": info["kind"], "title": title, "path": path, "batch_count": len(_batches(p)),
            "conflict_count": len(info.get("conflicts", [])), "duplicates": info.get("duplicates", 0),
            "published": info.get("published", 0), "mode": info["mode"]}


def detail(store, db, p):
    if not _info(p):
        return
    cache = {}
    conflicts = []
    for group in _info(p).get("conflicts", []):
        op, c = _claim_at(p["operations"], group["current"])
        if not c:
            continue
        options = []
        for ref in group["alternatives"]:
            other, incoming, candidate = _option(store, db, cache, ref)
            if candidate:
                options.append({"id": ref["digest"], "claim": candidate, "title": incoming["page"]["title"],
                                "key": ref["key"], "snapshot": {
                                    eid: (provenance.claim_snapshot(other, candidate) or {}).get(eid, "")
                                    for eid in candidate.get("evidence_ids", [])},
                                "created_at": other["created_at"]})
        conflicts.append({"id": group["id"], "key": group["current"]["key"], "title": op["page"]["title"],
                          "claim": c, "alternatives": options})
    p["source_review"] = {**summary(p), "batches": _batches(p), "conflicts": conflicts}


def verified_versions(store, p):
    """Require either one valid reading or provably equivalent versions of one cell."""
    from tcode_agent.evidence import EvidenceStore
    from . import reconciliation, table_reading

    groups = p.get("source_review", {}).get("conflicts", [])
    if not groups or p["trigger_kind"] not in {"paper_ingest", "paper_extraction"}:
        return {}
    ids = {eid for group in groups for option in (group, *group["alternatives"])
           for eid in option["claim"].get("evidence_ids", [])}
    records = EvidenceStore.get_many(ids, workdir=str(store.workdir))
    if provenance.document_problem(records.values(), store.workdir):
        return {}
    result = {}
    pages = {op["page"]["canonical_key"]: op["page"] for op in p["operations"] if op.get("page")}
    for group in groups:
        base = group["claim"]
        cell = _cell(base)
        if not cell or not group["alternatives"] or len(base.get("evidence_ids", [])) != 1:
            continue
        record = records.get(base["evidence_ids"][0])
        if not record:
            continue
        verified = []
        choices = (group, *group["alternatives"])
        for option in choices:
            claim = option["claim"]
            scope = claim.get("scope") or {}
            if (_cell(claim) != cell or scope.get("reviewed_edit")
                    or scope.get("schema") != measurements.SCHEMA
                    or claim.get("origin") != "configured_entity_extraction"
                    or claim.get("evidence_ids") != base["evidence_ids"]
                    # A verified reading may still be marked context-only.
                    # Preserve that status, never turn context into support.
                    or [l.get("relation") for l in claim.get("evidence_links", [])]
                    != [l.get("relation") for l in base.get("evidence_links", [])]
                    or any(l.get("relation") not in {"supports", "context_only"}
                           for l in claim.get("evidence_links", []))
                    or scope.get("entity_name") != base["scope"].get("entity_name")
                    or reconciliation.source_problem(claim, record)
                    or provenance.review_problem(claim, records, option.get("snapshot") if option is not group
                                                 else provenance.claim_snapshot(p, claim))):
                break
            if not measurements.current_issue(claim, records):
                verified.append("current" if option is group else option["id"])
        else:
            if len(verified) == 1 and all(o["key"] == group["key"] and not o["claim"]["scope"].get(
                    "attribution_pending") for o in choices):
                result[group["id"]] = verified[0]
            elif len(verified) == len(choices):
                choice = table_reading.equivalent_choice(choices, record, pages)
                if choice:
                    result[group["id"]] = choice
    return result


def apply_choices(store, db, p, choices):
    """Resolve only listed versions on this in-memory draft, within the caller's transaction."""
    from .store import WikiConflictError, WikiValidationError

    groups = {group["id"]: group for group in _info(p).get("conflicts", [])}
    if not isinstance(choices, dict) or not choices or set(choices) - groups.keys():
        raise WikiValidationError("请选择当前提案中的分歧")
    cache = {}
    for group_id, choice in choices.items():
        group = groups.pop(group_id)
        if choice == "current":
            continue
        ref = next((r for r in group["alternatives"] if r["digest"] == choice), None)
        if not ref:
            raise WikiValidationError("选项不存在，请刷新后重试")
        other, incoming, candidate = _option(store, db, cache, ref)
        op, old = _claim_at(p["operations"], group["current"])
        if not old or not candidate or _info(other)["key"] != _info(p)["key"]:
            raise WikiConflictError("原始建议不可用，请刷新提案")
        target = next((o for o in p["operations"] if o["page"]["canonical_key"] == ref["key"]), None)
        baseline = next((b for b in (op.get("before") or {}).get("claims", [])
                         if b["claim_id"] == old["claim_id"]), None)
        if target is not op and baseline:
            raise WikiConflictError("已有结论的归属变更请在测量核验中处理，不能直接改到其他页面")
        if target and any(c is not old and c["claim_id"] == candidate["claim_id"] for c in _claims(target)):
            raise WikiConflictError("所选版本与待审的另一条记录冲突，请重新核对")
        if old["statement"] in (op["page"].get("summary") or ""):
            op["page"]["summary"] = (op.get("before") or {}).get("summary", "")
        if (not op.get("generated_content") and op.get("before")
                and old["statement"] in (op["page"].get("content") or "")):
            raise WikiConflictError("当前正文含此结论，请先核对正文")
        _claims(op).remove(old)
        if baseline and baseline["claim_id"] != candidate["claim_id"]:
            op["page"]["claims"].append(baseline)
        _refresh(store, op)
        _copy_versions(p, other, candidate)
        _add(store, p["operations"], incoming, candidate)
        if _without_changes(op):
            p["operations"].remove(op)
    _info(p)["conflicts"] = list(groups.values())
    if not p["operations"]:
        raise WikiConflictError("没有可保存的变更，请忽略重复建议")


def resolve(store, pid, *, actor, expected_hash, choices):
    from .store import WikiConflictError

    with store._transaction() as db:
        p = _find(db, store, pid)
        if not p or p["status"] != "pending_review" or p["proposal_hash"] != expected_hash:
            raise WikiConflictError("提案已变化，请刷新")
        apply_choices(store, db, p, choices)
        child = _replace(store, db, p, [pid], actor, "proposal_conflicts_resolved")
        store._event(db, "source_review_choices", actor, proposal_id=child, payload={"choices": choices})
    for current in (child, pid):
        store._materialize_proposal(store.get_proposal(current))
    return {"proposal_id": child}


def _replace(store, db, base, source_ids, actor, event):
    from .store import WikiConflictError, _json, utc_now

    ops = base["operations"]
    meta = _info(base)
    limits = store._validate_operations(ops, require_evidence=True)
    if not limits["valid"] or any(len(_claims(op)) > 500 for op in ops):
        raise WikiConflictError("本次合并超出提案限制，请先处理部分待审内容再补充")
    for op in ops:
        op.pop("link_candidates", None)
    store._attach_link_candidates(db, ops, trigger_kind=base["trigger_kind"])
    revs = {op["before"]["page_id"]: op["before"]["revision"] for op in ops if op.get("before")}
    validation = base["validation"]
    warnings = [w for w in validation.get("warnings", []) if not re.match(r"^\d+ 条实验测量待(核实|归属)", w)]
    validation["warnings"] = list(dict.fromkeys([*warnings, *measurements.review_warnings(
        [c for _, c in _changes(ops)]
    )]))
    digest = _hash([ops, revs, base["trigger_doc_ids"], validation.get("evidence_snapshot"),
                    validation.get("claim_snapshots"), meta])
    pid = "wiki-proposal-" + uuid.uuid4().hex[:16]
    now = utc_now()
    db.execute(
        "INSERT INTO proposals(proposal_id,status,trigger_kind,trigger_doc_ids_json,base_revisions_json,"
        "operations_json,validation_json,proposal_hash,compiler_version,created_by,created_at,updated_at,"
        "parent_proposal_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (pid, "rechecking" if validation.get("remainder") else "pending_review",
         base["trigger_kind"], _json(base["trigger_doc_ids"]), _json(revs),
         _json(ops), _json(validation), digest, base["compiler_version"], actor, now, now, base["proposal_id"]),
    )
    db.executemany("UPDATE proposals SET status='superseded',superseded_by=?,updated_at=? "
                   "WHERE proposal_id=? AND status IN ('pending_review','rechecking')", [(pid, now, old) for old in source_ids])
    store._event(db, event, actor, proposal_id=pid, payload={"parents": source_ids})
    return pid


def _merge(store, db, base, incoming):
    from .store import WikiConflictError

    meta = _info(base)
    meta["batches"] = [*_batches(base), *_batches(incoming)]
    pending = _Index()
    for op, c in _changes(base["operations"]):
        pending.add(op["page"]["canonical_key"], c)
    pairs = list(_changes(incoming["operations"]))
    published, live_versions = _known_claims(store, db, pairs)
    counts = Counter(_cell(c) or (op["page"]["canonical_key"], _locator(c)) for op, c in pairs)
    for op, claim in pairs:
        key = op["page"]["canonical_key"]
        single = counts[_cell(claim) or (key, _locator(claim))] == 1
        match = published.match(key, claim, single)
        if match:
            old_key, old = match
            if (_snapshot_matches(incoming, claim, live_versions[old["claim_id"]])
                    and _duplicate(old_key, old, key, claim)):
                meta["published"] = meta.get("published", 0) + 1
                continue
        prior = pending.match(key, claim, single)
        if prior:
            old_key, old = prior
            if (_snapshot_matches(incoming, claim, provenance.claim_snapshot(base, old) or {})
                    and _duplicate(old_key, old, key, claim)):
                meta["duplicates"] = meta.get("duplicates", 0) + 1
            else:
                _add_conflict(meta, old_key, old, incoming, key, claim)
            continue
        target = next((o for o in base["operations"] if o["page"]["canonical_key"] == key), None)
        if target and op.get("before") and op["before"]["revision"] != (target.get("before") or {}).get("revision"):
            raise WikiConflictError("同一条目的基础版本不同，请先处理原提案")
        _copy_versions(base, incoming, claim)
        _add(store, base["operations"], op, claim)
    # Keep genuine page-only suggestions. Missing claims in a partial extract
    # never count as deletions from another batch.
    keys = {o["page"]["canonical_key"] for o in base["operations"]}
    for op in incoming["operations"]:
        if op["page"]["canonical_key"] not in keys and not _claims(op) and not op.get("before"):
            base["operations"].append(op)
    base["validation"].setdefault("warnings", []).extend(incoming["validation"].get("warnings", []))
    return _replace(store, db, base, [base["proposal_id"], incoming["proposal_id"]],
                    incoming["created_by"], "proposal_sources_merged")


def active_id(store, db, pid):
    """Resolve retries/deep links, never redirect a publication request."""
    visited = set()
    while pid and pid not in visited:
        visited.add(pid)
        row = db.execute("SELECT status,superseded_by FROM proposals WHERE proposal_id=?", (pid,)).fetchone()
        if not row or row["status"] != "superseded" or not row["superseded_by"]:
            break
        pid = row["superseded_by"]
    return pid


SOURCE_KEY = "json_extract(validation_json, '$.source_review.key')"


def collect(store, db, pid, key):
    row = db.execute("SELECT * FROM proposals WHERE status='pending_review' AND "
                     + SOURCE_KEY + "=? AND proposal_id<>? ORDER BY created_at,proposal_id LIMIT 1",
                     (key, pid)).fetchone()
    if row is None:
        return pid
    return _merge(store, db, store._row_proposal(row), _find(db, store, pid))


def migrate(store):
    """Reconcile legacy queues once. No model, network or original file needed."""
    from .store import WikiConflictError, _json

    marker = "source-review:v1"
    if store._meta_value(marker, ""):
        return
    changed = set()
    with store._transaction() as db:
        if db.execute("SELECT 1 FROM meta WHERE key=?", (marker,)).fetchone():
            return
        modes = {r[0]: r[1] for r in db.execute(
            "SELECT json_extract(result_json,'$.proposal_id'),json_extract(payload_json,'$.subset.mode') "
            "FROM jobs WHERE job_type='compile_document' AND json_valid(result_json) AND json_valid(payload_json)")}
        rows = db.execute("SELECT * FROM proposals WHERE status='pending_review' AND "
                          + SOURCE_KEY + " IS NULL ORDER BY created_at,proposal_id").fetchall()
        queue = []
        for row in rows:
            p = store._row_proposal(row)
            pid = p["proposal_id"]
            mode = modes.get(pid)
            if not mode and any(str(w).startswith("局部补抽") for w in p["validation"].get("warnings", [])):
                mode = "subset"
            info = describe(p["trigger_kind"], p["trigger_doc_ids"], p["operations"], mode=mode)
            if info:
                queue.append((bool(mode), pid, info))
        # The remainder after partial publication contains the new baseline.
        # Apply older supplements to it even if they finished first.
        for _, pid, info in sorted(queue, key=lambda item: item[0]):
            db.execute("UPDATE proposals SET validation_json=json_set(validation_json,'$.source_review',json(?)) "
                       "WHERE proposal_id=?", (_json(info), pid))
            try:
                current = collect(store, db, pid, info["key"])
            except WikiConflictError:
                # Incompatible old revisions or oversize batches stay separately
                # reviewable. They must not prevent opening the whole workspace.
                continue
            if current != pid:
                changed.update([current, pid, _find(db, store, current)["parent_proposal_id"]])
        db.execute("INSERT INTO meta(key,value) VALUES(?,?)", (marker, "1"))
    for pid in changed:
        store._materialize_proposal(store.get_proposal(pid))
