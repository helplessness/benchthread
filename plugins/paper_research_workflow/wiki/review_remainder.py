"""Owner-only decisions on an immutable set of unpublished changes."""
from __future__ import annotations

from . import provenance, source_review
from .review import build_review_model
from .store import WikiConflictError, WikiValidationError, _json, _loads


def state(db, pid):
    row = db.execute("SELECT event_id,payload_json FROM events WHERE proposal_id=? "
                     "AND event_type='review_disposition' ORDER BY rowid DESC LIMIT 1", (pid,)).fetchone()
    return {**_loads(row[1], {}), "version": row[0]} if row else {
        "version": "", "ignored": [], "accepted": {}, "reasons": {}}


def _save(store, db, p, actor, info, action):
    pid = p["proposal_id"]
    info["action"] = action
    if action != "clear":
        info.pop("cleared", None)
    info["version"] = store._event(db, "review_disposition", actor, proposal_id=pid,
                                   payload={k: v for k, v in info.items() if k != "version"})
    return info


def _entries(p):
    for op in p["review_model"]["operations"]:
        for change in op["claim_changes"]:
            yield change["change_id"], (op["operation_index"], change)


def _load(store, db, pid, body):
    p = source_review._find(db, store, pid)
    if (not p or p["status"] != "deferred" or p["trigger_kind"] != "paper_ingest"
            or p["proposal_hash"] != body.get("hash")):
        raise WikiConflictError("这批未采纳记录已变化，请刷新")
    info = state(db, pid)
    if body.get("version") != info["version"]:
        raise WikiConflictError("其他操作已更新记录，请刷新后重试")
    p["review_model"] = build_review_model(p["operations"])
    return p, info

def _active(p, info):
    return set(dict(_entries(p))) - set(info["ignored"]) - info["accepted"].keys()


def _guard_idle(db, pid, job=None):
    row = db.execute("SELECT job_id FROM jobs WHERE job_type='wiki_review' AND status IN ('queued','running') "
                     "AND json_extract(payload_json,'$.remainder_id')=? LIMIT 1", (pid,)).fetchone()
    if row and row[0] != job:
        raise WikiConflictError("Agent 正在处理这批记录，请稍后再试")


def disposition(store, pid, actor, body):
    with store._transaction() as db:
        p, info = _load(store, db, pid, body)
        _guard_idle(db, pid)
        ignored = set(info["ignored"])
        active = _active(p, info)
        op = body["action"]
        key = body.get("change_id")
        if op == "ignore" and isinstance(key, str) and key in active:
            ignored.add(key)
        elif op == "clear" and active and type(body.get("count")) is int and body["count"] == len(active) and not key:
            info["cleared"] = sorted(active)
            ignored.update(active)
        elif op == "restore" and isinstance(key, str) and key in ignored:
            ignored.remove(key)
        elif op == "restore_all" and ignored and type(body.get("count")) is int and body["count"] == len(ignored) and not key:
            ignored.clear()
        elif op == "undo_clear" and info.get("action") == "clear" and info.get("cleared"):
            ignored.difference_update(info["cleared"])
        else:
            raise WikiValidationError("未找到对应的未采纳记录，请刷新")
        info["ignored"] = sorted(ignored)
        return _save(store, db, p, actor, info, op)

def _refresh_page(store, db, op, created=None):
    """Only rebase additions when the original page identity is intact."""
    page = op["page"]
    target = page.get("page_id") or (created or {}).get(page.get("canonical_key"))
    if not target:
        return
    current = store._page_in_connection(db, target)
    if (not current or current["status"] != "canonical" or any(
            current.get(k) != page.get(k) for k in ("canonical_key", "title", "page_type"))):
        return
    incoming = list(source_review._changes([op]))
    if any(change["kind"] != "added" for change in build_review_model([op])["operations"][0]["claim_changes"]):
        return
    present = {c["claim_id"] for c in current["claims"]}
    if any(c["claim_id"] in present for _, c in incoming):
        return
    op.update(before=current, page={**current, "claims": [*current["claims"], *(c for _, c in incoming)]})
    if page.get("_sync_relations"):
        op["page"]["_sync_relations"] = True


def _project(store, db, p, info, ids):
    from .review import derive_selected_operations

    mapping = {}
    picks = []
    for row in p["review_model"]["operations"]:
        selected = [c for c in row["claim_changes"] if c["change_id"] in ids]
        if not selected:
            continue
        for change in selected:
            if change["claim_key"] in mapping:
                raise WikiConflictError("发现重复的结论标识，请核对来源")
            mapping[change["claim_key"]] = change["change_id"]
        picks.append({"operation_index": row["operation_index"], "include_operation": True,
                      "accepted_claim_change_ids": [c["change_id"] for c in selected]})
    ops, _, _ = derive_selected_operations(p["operations"], {"operations": picks})
    # The first manual correction may itself have created this page. Only
    # follow the ID from an accepted receipt in this batch, never a title hit.
    created = {}
    if info["accepted"] and any(not op["page"].get("page_id") for op in ops):
        created = dict(db.execute(
            "SELECT json_extract(a.value,'$.page.canonical_key'),json_extract(a.value,'$.page.page_id') "
            "FROM proposals p,json_each(p.applied_operations_json) a WHERE p.status='applied' "
            "AND p.proposal_id IN (SELECT value FROM json_each(?))",
            (_json(sorted(set(info["accepted"].values()))),)))
    # derive_selected_operations returns only the write payload. Retain the
    # baseline for the diff, or existing claims would be treated as additions.
    for op, pick in zip(ops, picks, strict=True):
        op["before"] = p["operations"][pick["operation_index"]].get("before")
        _refresh_page(store, db, op, created)
    source = source_review._info(p)
    if source:
        source["conflicts"] = [g for g in source.get("conflicts", []) if g["current"]["claim_id"] in mapping]
    p["validation"]["remainder"] = {"id": p["proposal_id"], "hash": p["proposal_hash"],
                                   "version": info["version"], "mapping": mapping}
    p.pop("review_model", None)
    p["operations"] = ops
    p["base_revisions"] = {op["before"]["page_id"]: op["before"]["revision"] for op in ops if op.get("before")}
    p["status"] = "pending_review"

def summary(info, total):
    return {"count": total - len(info["ignored"]) - len(info["accepted"]),
            "ignored": len(info["ignored"]), "version": info["version"]}


def interrupted_votes(store, p):
    """Only resume an unfinished retry on exactly the same input and decisions."""
    from contextlib import closing

    meta = p.get("validation", {}).get("remainder") or {}
    if not meta.get("job") or p.get("status") != "rechecking" or p.get("parent_proposal_id") != meta["id"]:
        return {}
    with closing(store._connect()) as db:
        row = db.execute(
            "SELECT m.value,j.job_id FROM proposals p "
            "JOIN meta m ON m.key='review:' || p.proposal_id "
            "JOIN jobs j ON j.job_id=json_extract(p.validation_json,'$.remainder.job') "
            "WHERE p.parent_proposal_id=? AND p.proposal_hash=? AND p.status='rechecking' "
            "AND json_extract(p.validation_json,'$.remainder.version')=? "
            "AND j.status='failed' AND j.job_type='wiki_review' "
            "AND json_extract(j.payload_json,'$.remainder_id')=? "
            "ORDER BY p.rowid DESC LIMIT 1",
            (meta["id"], p["proposal_hash"], meta["version"], meta["id"])).fetchone()
    if row:
        saved = _loads(row[0], {})
        if saved.get("job_id") == row[1] and saved.get("hash") == p["proposal_hash"]:
            return saved
    return {}


def handle(store, pid, actor, body, *, job=None, shared=None):
    if body["action"] in {"ignore", "clear", "restore", "restore_all", "undo_clear"}:
        return disposition(store, pid, actor, body)
    if body.get("publish") is not True or not callable(shared):
        raise WikiValidationError("请确认本次入库")
    if body["action"] == "adopt":
        return _adopt(store, pid, actor, body, shared)
    if body["action"] != "retry_held" or not job:
        raise WikiValidationError("未知的未采纳操作")
    with store._transaction() as db:
        p, info = _load(store, db, pid, body)
        _guard_idle(db, pid, job)
        active = _active(p, info)
        if not active or len(active) != body.get("count"):
            raise WikiConflictError("未采纳数量已变化，请刷新后重试")
        _project(store, db, p, info, active)
        p["validation"]["remainder"]["job"] = job
        child = source_review._replace(store, db, p, [], actor, "review_retried")
    return store.get_proposal(child)


def assert_current(db, p, job):
    meta = p["validation"]["remainder"]
    row = db.execute("SELECT status,proposal_hash FROM proposals WHERE proposal_id=?", (meta["id"],)).fetchone()
    info = state(db, meta["id"])
    if (not row or row[0] != "deferred" or row[1] != meta["hash"]
            or info["version"] != meta["version"] or meta.get("job") != job):
        raise WikiConflictError("原审核已撤销或有新决定，已停止写入")
    return info

def already_present(store, db, p, actor):
    """Close a completely redundant recheck only when each match is proven."""
    meta = p["validation"]["remainder"]
    info = assert_current(db, p, meta["job"])
    if set(meta.get("present", [])) != set(meta["mapping"].values()):
        raise WikiConflictError("无法确认所有结论均已入库，已保留未采纳记录")
    for key in meta["present"]:
        info["accepted"][key] = p["proposal_id"]
        info["reasons"].pop(key, None)
    _save(store, db, {"proposal_id":meta["id"]}, actor, info, "present")


def record_skipped(store, db, batch, pid):
    """Re-key a reversible decision against the deferred draft, never the published one."""
    p = source_review._find(db, store, pid)
    p["review_model"] = build_review_model(p["operations"])
    info = state(db, pid)
    def identity(proposal, index, change):
        return proposal["operations"][index]["page"]["canonical_key"], change["claim_key"]
    skipped = {identity(batch.p, idx, c): k for k, (idx, c) in _entries(batch.p)
               if k in batch.ignored or k in batch.present}
    for key, (idx, change) in _entries(p):
        original = skipped.get(identity(p, idx, change))
        if original in batch.present:
            info["accepted"][key] = batch.pid
        elif original in batch.ignored:
            info["ignored"].append(key)
            info["reasons"][key] = batch.held[original]
    if len(info["ignored"]) != len(batch.ignored) or len(info["accepted"]) != len(batch.present):
        raise WikiConflictError("无法对应已收录或忽略项，已保留原记录")
    _save(store, db, p, batch.actor, info, "screened")


def settle(store, db, batch, result):
    """Associate a new publication with the old record, not a second inbox."""
    meta = batch.p["validation"]["remainder"]
    info = assert_current(db, batch.p, batch.job)
    accepted = {key for page in batch.pages.values() for key in page["ids"]}
    accepted.update(getattr(batch, "present", {}))
    for key in meta.get("present", []):
        info["accepted"][key] = batch.pid
        info["reasons"].pop(key, None)
    for key, (_, change) in _entries(batch.p):
        original = meta["mapping"].get(change["claim_key"])
        if not original:
            raise WikiConflictError("复核条目无法对应原始结论")
        if key in accepted:
            info["accepted"][original] = batch.pid
            info["reasons"].pop(original, None)
        elif key in batch.held:
            info["reasons"][original] = batch.held[key]
            if key in getattr(batch, "ignored", ()):
                info["ignored"].append(original)
    _save(store, db, {"proposal_id": meta["id"]}, batch.actor, info,
          "retry" if batch.job else "adopt")
    result["remaining_proposal_id"] = meta["id"]
    result["held"] = len(set(meta["mapping"].values()) - info["accepted"].keys() - set(info["ignored"]))
    if not batch.job:
        result["disposition"] = info


def undo(store, db, pid, actor):
    row = db.execute("SELECT json_extract(validation_json,'$.remainder.id') FROM proposals "
                     "WHERE proposal_id=?", (pid,)).fetchone()
    if not row or not row[0]:
        return
    _guard_idle(db, row[0])
    info = state(db, row[0])
    info["accepted"] = {k:v for k,v in info["accepted"].items() if v != pid}
    _save(store, db, {"proposal_id": row[0]}, actor, info, "undo")


def guard_undo(db, pid):
    _guard_idle(db, pid)
    if any(db.execute("SELECT 1 FROM proposals WHERE proposal_id=? AND status='applied'", (ref,)).fetchone()
           for ref in set(state(db, pid)["accepted"].values())):
        raise WikiConflictError("未采纳记录已有后续入库，请先撤销后续批次")


def map_choice(p, group, choice):
    meta = p["validation"].get("remainder")
    if not meta or choice == "current":
        return
    old = group["current"]["claim_id"]
    target = next((r["claim_id"] for r in group["alternatives"] if r["digest"] == choice), "")
    if target != old:
        if not target or target in meta["mapping"]:
            raise WikiValidationError("选中的版本已变更或与其他记录重合")
        meta["mapping"][target] = meta["mapping"].pop(old)

def _one(p):
    entries = [(op, c) for op in build_review_model(p["operations"])["operations"] for c in op["claim_changes"]]
    if len(entries) != 1 or entries[0][1]["kind"] != "added":
        raise WikiConflictError("只可追加一条未入库结论，不能覆盖已有内容")
    return entries[0]


def _edit(store, db, p, body, actor):
    from . import measurement_review, measurements

    source = source_review._info(p)
    for group in list(source.get("conflicts", [])):
        choice = body.get("choice")
        if not isinstance(choice, str) or not choice:
            raise WikiValidationError("请选择已核对的原文版本")
        map_choice(p, group, choice)
        source_review.apply_choices(store, db, p, {group["id"]: choice})
    row, change = _one(p)
    op = p["operations"][row["operation_index"]]
    claim = next(c for c in op["page"]["claims"] if c["claim_id"] == change["claim_key"])
    scope = claim.setdefault("scope", {})
    if not claim.get("evidence_ids") or not provenance.claim_snapshot(p, claim):
        raise WikiConflictError("缺少原始证据或版本，请重新生成建议")
    text, target = body.get("statement"), body.get("target")
    if target is not None and (not isinstance(target, dict) or set(target) != {"page_id", "revision"}
                               or not isinstance(target["page_id"], str) or type(target["revision"]) is not int):
        raise WikiValidationError("请选择有效的已有条目")
    if scope.get("schema") == measurements.SCHEMA:
        if text is not None:
            raise WikiValidationError("请通过测量字段修正，不可仅改文字")
        if body.get("correction") is not None:
            measurement_review.revise(store, db, p, [change["change_id"]], None, actor, correction=body["correction"])
        if target:
            _, current = _one(p)
            measurement_review.revise(store, db, p, [current["change_id"]], target, actor)
    else:
        if body.get("correction") is not None:
            raise WikiValidationError("这不是可修正的测量")
        if not isinstance(text, str) or not 1 <= len(text.strip()) <= 2000:
            raise WikiValidationError("请填写 1 至 2000 字的结论")
        if scope.get("metrics") and text.strip() != claim["statement"]:
            raise WikiValidationError("结构化记录须核对原始字段，不能仅修改文字")
        if target:
            dest = store._page_in_connection(db, target["page_id"])
            if not dest or dest["status"] != "canonical" or dest["revision"] != target["revision"]:
                raise WikiConflictError("目标条目已变化，请重新选择")
            if claim.get("origin") == "configured_entity_extraction" and dest["page_type"] != scope.get("entity_type"):
                raise WikiValidationError("结构化结论只能改到同类型条目")
            if scope.get("metrics"):
                raise WikiValidationError("结构化归属请在测量核验中处理")
            p["operations"] = [{"type": "upsert_page", "before": dest,
                                "page": {**dest, "claims": [*dest["claims"], claim]}}]
            scope.update(entity_type=dest["page_type"], entity={"title": dest["title"],
                         "canonical_key": dest["canonical_key"]})
        scope["reviewed_edit"] = {"actor": actor, "parent": p["proposal_id"]}
        claim["statement"] = text.strip()
    # Keep exactly one append, ordered against the selected target, with no draft page fields.
    row, change = _one(p)
    op = p["operations"][row["operation_index"]]
    _refresh_page(store, db, op)
    p["operations"] = [op]
    _one(p)

def _adopt(store, pid, actor, body, shared):
    from .review_publication import Publication
    from .store import utc_now

    class ConfirmedClaim:
        """Run validation, one append, history and disposition inside the same transaction."""

        def prepare(self, store, db):
            source, info = _load(store, db, pid, body)
            _guard_idle(db, pid)
            cid = body.get("change_id")
            if not isinstance(cid, str) or cid not in _active(source, info):
                raise WikiConflictError("这条记录已经处理，请刷新")
            _project(store, db, source, info, {cid})
            _edit(store, db, source, body, actor)
            child = source_review._replace(store, db, source, [], actor, "review_corrected")
            p = source_review._find(db, store, child)
            p["review_model"] = build_review_model(p["operations"])
            batch = self.batch = Publication(store, p, None, actor, {}, shared)
            batch.actor = actor
            batch.index, batch.change = 0, _one(p)[1]
            projected, selection = batch._append(store, db)
            # The owner confirmed the immutable source, not the internal
            # child created under this lock. The receipt hashes the child.
            return {**projected, "proposal_hash": source["proposal_hash"]}, selection

        def record(self, store, db, page_id, prior, actor):
            revision = db.execute("SELECT revision FROM pages WHERE page_id=?", (page_id,)).fetchone()[0]
            batch = self.batch
            batch.pages[0] = {"page_id": page_id, "revision": revision, "before": revision-1,
                              "relations": prior[page_id], "ids": [batch.change["change_id"]]}
            batch.published = 1
            result = {"proposal_id": batch.pid, "stopped": False}
            batch._receipt(db, utc_now(), result)
            settle(store, db, batch, result)
            return {**result, "page_id": page_id}

    batch = ConfirmedClaim()
    result = store.approve_and_apply_proposal(pid, actor=actor, expected_hash=body.get("hash"), publication=batch)
    store._materialize_page(store.get_page(result["page_id"]))
    store._materialize_proposal(store.get_proposal(result["proposal_id"]))
    store._materialize_indexes()
    return result
