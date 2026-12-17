"""Journal a delegated review one claim at a time, with one undo record."""
from __future__ import annotations

from . import provenance, review_remainder, source_review
from .review import approval_hash, build_review_model, normalize_review_selection
from .store import WikiConflictError, WikiValidationError, _json, _loads, utc_now


def _policy(db):
    row = db.execute("SELECT value FROM meta WHERE key='review:policy:v1'").fetchone()
    return _loads(row[0], {}) if row else {"mode": "assist", "types": []}


def _guard(db, pid, digest, policy, job):
    row = db.execute("SELECT status,proposal_hash FROM proposals WHERE proposal_id=?", (pid,)).fetchone()
    running = db.execute("SELECT 1 FROM jobs WHERE job_id=? AND status='running'", (job,)).fetchone()
    if (not row or row[0] != "publishing" or row[1] != digest or not running
            or _policy(db) != policy or policy["mode"] == "manual"):
        raise WikiConflictError("提案、任务或审核权限已变化，停止写入")


class Publication:
    """Only called internally. The authenticated request cannot supply a selection."""

    def __init__(self, store, proposal, job, actor, policy, shared):
        self.store = store
        self.p = proposal
        self.pid = proposal["proposal_id"]
        self.digest = proposal["proposal_hash"]
        self.job = job
        self.actor = "wiki_reviewer:" + actor
        self.policy = policy
        self.shared = shared
        self.total = proposal["review_model"]["change_count"]
        self.pages = {}
        self.published = 0
        self.held = {}
        self.ignored = set()
        self.present = {}
        self.remainder = proposal["validation"].get("remainder")

    def begin(self):
        with self.store._transaction() as db:
            if self.remainder:
                review_remainder.assert_current(db, self.p, self.job)
            row = db.execute(
                "UPDATE proposals SET status='publishing' WHERE proposal_id=? AND status=? "
                "AND proposal_hash=? AND trigger_kind='paper_ingest'",
                (self.pid,"rechecking" if self.remainder else "pending_review",self.digest))
            if row.rowcount != 1:
                raise WikiConflictError("提案已被处理")
            _guard(db, self.pid, self.digest, self.policy, self.job)
            self._progress(db)

    def _progress(self, db, *, adding=False):
        published = self.published + int(adding)
        pages = len(self.pages) + int(adding and self.index not in self.pages)
        n = published + len(self.held)
        live = {"phase": "publish", "total": self.total, "reviewed": n, "remaining": self.total - n,
                "published": published, "held": len(self.held) - len(self.ignored) - len(self.present), "pages": pages}
        if self.present:
            live["already_present"] = len(self.present)
        if self.ignored:
            live["ignored"] = len(self.ignored)
        db.execute("UPDATE jobs SET result_json=?,progress=?,message=?,updated_at=? WHERE job_id=?",
                   (_json({"live": live, "proposal_id": self.pid}), n / max(self.total, 1),
                    f"已入库 {published} 条，未采纳 {live['held']} 条", utc_now(), self.job))

    def publish(self, index, change):
        self.index = index
        self.change = change
        outcome = self.store.approve_and_apply_proposal(
            self.pid, actor=self.actor, expected_hash=self.digest, publication=self)
        if isinstance(outcome, dict) and outcome.get("existing_claim_id"):
            self.present[change["change_id"]] = outcome["existing_claim_id"]
            self.hold(change, "已有条目已收录同一原文")
            return
        page_id, revision, prior = outcome
        # This runs only after the transaction commits. A rolled-back insert
        # must never count toward the receipt or the next optimistic revision.
        page = self.pages.setdefault(index, {"page_id": page_id, "before": revision - 1,
                                             "relations": prior, "ids": []})
        page["revision"] = revision
        page["ids"].append(change["change_id"])
        self.published += 1
        return page_id

    def prepare(self, store, db):
        """Project one append onto the *live* page; never copy draft body or aliases."""
        _guard(db, self.pid, self.digest, self.policy, self.job)
        if self.remainder:
            review_remainder.assert_current(db, self.p, self.job)
        return self._append(store, db)

    def _append(self, store, db):
        op = self.p["operations"][self.index]
        original = op["page"]
        claim = dict(self.change["after"])
        cid = claim["claim_id"]
        if self.remainder and cid not in self.remainder["mapping"]:
            raise WikiValidationError("这条结论不属于本次复核范围")
        if (self.change["kind"] != "added" or not claim.get("evidence_ids")
                or cid in source_review.conflict_claims(self.p)
                or db.execute("SELECT 1 FROM claims WHERE claim_id=?", (cid,)).fetchone()):
            raise WikiValidationError("不是独立的新结论，或来源有分歧")
        if not provenance.claim_snapshot(self.p, claim):
            raise WikiValidationError("缺少证据版本快照")
        previous = self.pages.get(self.index)
        page_id = previous["page_id"] if previous else original.get("page_id")
        current = store._page_in_connection(db, page_id) if page_id else None
        if page_id:
            expected = previous["revision"] if previous else self.p["base_revisions"].get(page_id)
            if (not current or current["revision"] != expected or current["status"] != "canonical"
                    or current["canonical_key"] != original["canonical_key"]
                    or current["page_type"] != original["page_type"]
                    or current["title"] != original["title"]):
                raise WikiValidationError("页面有新版本或身份变化")
            target = dict(current)
        else:
            if op.get("before") or original.get("status", "canonical") != "canonical":
                raise WikiValidationError("不能替换已有页面或改变状态")
            target = {k: original[k] for k in ("canonical_key", "title", "page_type", "slug") if k in original}
            target.update(status="canonical", origin="compiler", content="", summary="", aliases=[])
        if self.shared({**target, "page_id": page_id or ""}):
            raise WikiValidationError("共享中的条目不自动变更")
        if self.job and any(link["relation"] == "context_only" for link in claim.get("evidence_links", [])):
            claim.update(support_status="supported",
                         scope={**claim["scope"], "evidence_relation": "supports"},
                         evidence_links=[{**link, "relation": "supports", "note": "Agent 核对原文摘录后采纳"}
                                         for link in claim["evidence_links"]])
        prior = target.get("claims", [])
        target["claims"] = [*prior, claim]
        # Keep existing prose and links. Only extend generated claim lists.
        if not current or current["content"] == store._default_content(current["summary"], prior):
            target["content"] = store._default_content(target["summary"], target["claims"])
        docs = set(target.get("source_doc_ids", []))
        doc = (claim.get("scope") or {}).get("source_doc_id")
        if doc:
            docs.add(doc)
        elif len(self.p["trigger_doc_ids"]) == 1:
            docs.update(self.p["trigger_doc_ids"])
        target["source_doc_ids"] = sorted(docs)
        if original.get("_sync_relations"):
            target["_sync_relations"] = True
        operation = {"type": "upsert_page", "page": target}
        if current:
            operation["before"] = current
        if op.get("independent_of"):
            operation["independent_of"] = op["independent_of"]
        one = {**self.p, "operations": [operation], "status": "pending_review",
               "base_revisions": {page_id: current["revision"]} if current else {}}
        changes = build_review_model([operation])["operations"][0]["claim_changes"]
        if len(changes) != 1 or changes[0]["kind"] != "added":
            raise WikiValidationError("不能覆盖已有结论")
        return one, {"operations": [{"operation_index": 0, "include_operation": True,
                                     "include_page_fields": bool(current),
                                     "accepted_claim_change_ids": [changes[0]["change_id"]]}]}

    def record(self, store, db, page_id, prior, actor):
        revision = db.execute("SELECT revision FROM pages WHERE page_id=?", (page_id,)).fetchone()[0]
        self._progress(db, adding=True)
        store._event(db, "review_claim_published", actor, proposal_id=self.pid, page_id=page_id, payload={
            "job_id": self.job, "index": self.index, "change_id": self.change["change_id"],
            "revision": revision, "prior": prior[page_id] if self.index not in self.pages else []})
        return page_id, revision, prior[page_id]

    def hold(self, change, reason):
        self.held[change["change_id"]] = reason
        if change.get("ignore_noise"):
            self.ignored.add(change["change_id"])
        if len(self.held) % 10 == 0:
            with self.store._transaction() as db:
                _guard(db, self.pid, self.digest, self.policy, self.job)
                self._progress(db)

    def finish(self, *, stopped=False):
        """Commit the single receipt. Interrupted items stay pending, never silently rejected."""
        store = self.store
        with store._transaction() as db:
            row = db.execute("SELECT status FROM proposals WHERE proposal_id=?", (self.pid,)).fetchone()
            if not row or row[0] != "publishing":
                raise WikiConflictError("本批次已结束")
            now = utc_now()
            if stopped:
                self.ignored.clear()
                self.present.clear()
            held_count = len(self.held) - len(self.ignored) - len(self.present)
            result = {"proposal_id": self.pid, "published": self.published, "held": 0 if stopped else held_count,
                      "pages": len(self.pages), "total": self.total, "stopped": stopped,
                      "remaining": self.total - self.published if stopped else 0}
            if self.ignored or self.present:
                _guard(db, self.pid, self.digest, self.policy, self.job)
            if self.present:
                result["already_present"] = len(self.present)
                store._event(db, "review_existing_passages", self.actor, proposal_id=self.pid,
                             payload={"job_id": self.job, "matches": self.present})
            if self.ignored:
                result["ignored"] = len(self.ignored)
            if self.remainder:
                if self.pages:
                    self._receipt(db, now, result)
                else:
                    db.execute("UPDATE proposals SET status='rechecking',updated_at=? WHERE proposal_id=?", (now,self.pid))
                review_remainder.settle(store, db, self, result)
                rest = ""
            elif not self.pages:
                state = "pending_review" if stopped else "deferred"
                db.execute("UPDATE proposals SET status=?,updated_at=? WHERE proposal_id=?", (state, now, self.pid))
                rest = self.pid
            else:
                rest = self._receipt(db, now, result)
                if rest and not stopped:
                    db.execute("UPDATE proposals SET status='deferred' WHERE proposal_id=?", (rest,))
            if rest:
                result["remaining_proposal_id"] = rest
            if self.held and not stopped and not self.remainder:
                reasons = {c["claim_key"]: self.held[c["change_id"]] for op in self.p["review_model"]["operations"]
                           for c in op["claim_changes"] if c["change_id"] in self.held}
                store._event(db, "review_held", self.actor, proposal_id=rest or self.pid,
                             payload={"job_id": self.job, "reasons": reasons, "parent": self.pid})
                if self.ignored or self.present:
                    review_remainder.record_skipped(store, db, self, rest or self.pid)
            db.execute("UPDATE jobs SET result_json=?,updated_at=? WHERE job_id=?",
                       (_json(result), now, self.job))
        for page in self.pages.values():
            store._materialize_page(store.get_page(page["page_id"]))
        if self.pages:
            store._materialize_indexes()
        for pid in set(filter(None, (self.pid, rest))):
            store._materialize_proposal(store.get_proposal(pid))
        return result

    def _receipt(self, db, now, result):
        store = self.store
        operations, picks, touched, versions, bases, relations = [], [], [], {}, {}, {}
        for i, page in sorted(self.pages.items()):
            pid = page["page_id"]
            versions[pid] = page["revision"]
            bases[pid] = page["before"]
            relations[pid] = page["relations"]
            touched.append(pid)
            snapshot = db.execute("SELECT snapshot_json FROM revisions WHERE page_id=? AND revision=?",
                                  (pid, versions[pid])).fetchone()
            operations.append({"type": "upsert_page", "page": _loads(snapshot[0], {})})
            picks.append({"operation_index": i, "include_operation": True, "accepted_claim_change_ids": page["ids"]})
        selection = normalize_review_selection(self.p["review_model"], {"operations": picks})
        # A relation's target may have received its ID later in this batch.
        # Do not rewrite relations if someone already edited the source.
        reconcile = []
        for i, op in zip(sorted(self.pages), operations, strict=True):
            page = op["page"]
            if not self.p["operations"][i]["page"].get("_sync_relations"):
                continue
            row = db.execute("SELECT revision FROM pages WHERE page_id=?", (page["page_id"],)).fetchone()
            if row and row[0] == versions[page["page_id"]]:
                reconcile.append({"page": {**page, "_sync_relations": True}})
        if reconcile:
            store._sync_entity_relations(db, self.p, reconcile)
        digest = approval_hash(proposal_hash=self.digest, selection=selection, applied_operations=operations)
        result["approval_hash"] = digest
        rest = "" if self.remainder else store._stage_remaining(
            db, self.p, selection, touched, self.actor, published=operations)
        message = "已人工确认并入库 1 条"
        if self.job:
            message = f"Agent 已入库 {self.published} 条"
            message += " · 已停止" if result["stopped"] else f"，未采纳 {result['held']} 条"
            if self.ignored:
                message += f"，已忽略 {len(self.ignored)} 条"
            if self.present:
                message += f"，已有收录 {len(self.present)} 条"
        db.execute("UPDATE proposals SET status='applied',reviewed_by=?,review_comment=?,reviewed_at=?,"
                   "updated_at=?,applied_at=?,review_selection_json=?,applied_operations_json=?,approval_hash=? "
                   "WHERE proposal_id=?", (self.actor, message, now, now, now, _json(selection),
                                          _json(operations), digest, self.pid))
        store._event(db, "proposal_applied", self.actor, proposal_id=self.pid, payload={
            "page_ids": touched, "approval_hash": digest, "comment": message, "job_id": self.job,
            "applied_revisions": versions, "base_revisions": bases, "prior_relations": relations,
            "remaining_proposal_id": rest, "selection": selection})
        return rest


def recover(store, job):
    """Owner died mid-write. Seal only *committed* events, never resume authority."""
    result = job["result"]
    pid = result.get("proposal_id")
    if not pid or result.get("live", {}).get("phase") != "publish":
        return result
    p = store.get_proposal(pid)
    if p["status"] != "publishing":
        return store.get_job(job["job_id"])["result"]
    from contextlib import closing
    with closing(store._connect()) as db:
        rows = db.execute(
            "SELECT actor,page_id,payload_json FROM events WHERE proposal_id=? AND event_type='review_claim_published' "
            "AND json_extract(payload_json,'$.job_id')=? ORDER BY rowid", (pid,job["job_id"])).fetchall()
    actor = rows[0]["actor"].removeprefix("wiki_reviewer:") if rows else ""
    batch = Publication(store, p, job["job_id"], actor, {}, None)
    for row in rows:
        evt = _loads(row["payload_json"], {})
        info = batch.pages.setdefault(evt["index"], {"page_id":row["page_id"], "before":evt["revision"]-1,
                                                      "relations":evt["prior"], "ids":[]})
        info["revision"] = evt["revision"]
        info["ids"].append(evt["change_id"])
        batch.published += 1
    try:
        return batch.finish(stopped=True)
    except WikiConflictError:
        return store.get_job(job["job_id"])["result"]
