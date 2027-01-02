"""Human review of exact finding passages against project-scoped sources.

Only explicit finding/knowledge references and saved experiment snapshots are
eligible. The review log never edits the finding, resolves a conflict, or
promotes a draft or model prediction to experimental evidence.
"""
from __future__ import annotations

import json
import uuid
from contextlib import closing

from ..evidence.assets import asset_checker
from ..evidence.store import EvidenceStore
from .batches import review_batches
from .hypothesis_map import HypothesisMap, RELATIONS
from .models import canonical_json, sha256_text, utc_now_iso
from .store import ResearchEventStore


def add_review_advisories(findings, *, tenant_id, user_id, workspace_id, workdir, settings=None):
    """Annotate displayed copies. Acknowledging comments never revises the finding."""
    selected = {(item["research_id"], item["finding_id"], item["current_revision"]): item
                for item in findings if item.get("status") in {"active", "context_limited"}}
    if not selected:
        return
    db = ResearchEventStore.read_connection(workdir, settings=settings)
    if db is None:
        return
    with closing(db):
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='research_finding_reviews'").fetchone():
            return  # Older read-only journals have no review log.
        # A new decision supersedes only the same source. Never export a review
        # ID, source excerpt, comment, reviewer or acknowledgement.
        ids = [key[1] for key in selected]
        for offset in range(0, len(ids), 500):
            chunk = ids[offset:offset + 500]
            rows = db.execute(
                "SELECT research_id, finding_id, finding_revision, decision FROM research_finding_reviews "
                "WHERE sequence IN (SELECT MAX(sequence) FROM research_finding_reviews "
                "WHERE tenant_id=? AND user_id=? AND workspace_id=? "
                f"AND finding_id IN ({','.join('?' for _ in chunk)}) GROUP BY research_id, finding_id, source_key) "
                "AND decision IN ('revise','defer')",
                (tenant_id, user_id, workspace_id, *chunk),
            )
            for project, finding, revision, decision in rows:
                item = selected.get((project, finding, revision))
                if item is not None and item.get("review_advisory") != "revise":
                    item["review_advisory"] = decision


def review_advisory_count(findings):
    return sum(1 for item in findings if isinstance(item, dict) and item.get("review_advisory") in ("revise", "defer"))


class ReviewConflict(ValueError):
    """One of the records displayed to the reviewer is no longer current."""


_SCOPE = "tenant_id=? AND user_id=? AND workspace_id=? AND research_id=?"
_KINDS = {"measurement": "实测", "prediction": "预测", "literature": "文献读数"}


def _batch_description(batch, kind):
    values = batch.get("values") or []
    fields = [
        f"{kind} · {batch.get('metric', '')} · {batch.get('unit', '')}",
        f"测量条件 · {batch.get('conditions') or '未填写'}",
        f"方法 · {batch.get('method') or '未填写'}",
        f"读数 · {len(values)} 次 · 均值 {batch.get('mean', '未记录')}",
        "，".join(map(str, values[:200])) + ("（仅展示前 200 次）" if len(values) > 200 else ""),
    ]
    for label, name in (("出处", "reference"), ("更正原因", "correction_reason"), ("文件版本", "sha256")):
        if batch.get(name):
            fields.append(f"{label} · {batch[name]}")
    if batch.get("issues"):
        fields.append("注意 · " + "，".join(map(str, batch["issues"])))
    return "\n".join(fields)


def _batch_sources(experiment, selected_key=""):
    """Follow explicit correction IDs within the same experiment, session and goal."""
    records = json.loads(experiment["goal_records_json"] or "[]")
    roots = {}
    sources = {}
    # Snapshots are appended in save order. A late export of an earlier
    # revision must never undo a correction or restore a stale comparison.
    for record in sorted(records, key=lambda item: item.get("revision", 0)):
        if not record.get("batches"):
            continue
        scope = (experiment["experiment_id"], record["session_id"], record["goal_id"])
        for batch in review_batches(record["batches"]):
            previous = batch.get("supersedes_id")
            original = roots.get((*scope, previous), previous) if previous else batch["id"]
            roots[(*scope, batch["id"])] = original
            key = "batch:" + sha256_text(canonical_json([*scope, original])).removeprefix("sha256:")
            if selected_key and key != selected_key:
                continue
            # Saving the same readings in a later progress snapshot is not
            # a change. A corrected baseline, method, unit or result is.
            version = sha256_text(canonical_json(batch)).removeprefix("sha256:")
            warning = batch.get("review_note") or ""
            kind = _KINDS.get(batch.get("kind"), "记录")
            item = {
                "key": key, "kind": "batch", "version": version,
                "title": f"{experiment['title']} · {batch['label']}（{kind}）",
                "locator": f"目标 v{record['revision']} · {batch.get('conditions', '')}",
                "status": "stale" if warning else "active", "notice": warning,
            }
            if selected_key:
                item.update(content=_batch_description(batch, kind), record_id=record["id"], batch_id=batch["id"])
            sources[key] = item
    return sources


class FindingReviews:
    def __init__(self, research_id, manager):
        self.research_id = research_id
        self.manager = manager
        self.workdir = manager.workdir.as_posix()
        self.scope = (manager.tenant_id, manager.user_id, manager.workspace_id, research_id)
        self.project = manager._project(research_id)

    def _connect(self):
        return ResearchEventStore._connect(self.workdir, settings=self.manager.settings)

    def _evidence_ids(self, db):
        ids = {row["object_id"] for row in db.execute(
            f"SELECT object_id FROM research_knowledge_links WHERE {_SCOPE} AND object_type='evidence' "
            "AND superseded_by='' AND state NOT IN ('removed','missing','retracted')", self.scope)}
        for row in db.execute(f"SELECT evidence_ids_json FROM research_findings WHERE {_SCOPE}", self.scope):
            ids.update(json.loads(row["evidence_ids_json"]))
        return {key for key in ids if key and not key.startswith("event:")}

    def _batches(self, db, selected_key=""):
        result = {}
        for item in db.execute(
            f"SELECT experiment_id, title, goal_records_json FROM research_experiments WHERE {_SCOPE} "
            "AND goal_records_json != '[]' ORDER BY updated_at DESC", self.scope
        ):
            result.update(_batch_sources(item, selected_key))
            if selected_key and selected_key in result:
                break
        return result

    def batch_excerpt(self, experiment_id, record_id, batch_id, expected=""):
        """Read exactly one saved batch, including any later correction flags."""
        if self.project.status == "archived":
            raise ReviewConflict("课题已归档")
        with closing(self._connect()) as db:
            experiment = db.execute(
                f"SELECT title, goal_records_json FROM research_experiments WHERE {_SCOPE} AND experiment_id=?",
                (*self.scope, experiment_id)).fetchone()
        records = json.loads(experiment["goal_records_json"] or "[]") if experiment else []
        selected = next((r for r in records if r["id"] == record_id), None)
        if not selected:
            raise LookupError("该实验快照不在当前课题中")
        snapshots = [r for r in records if r["session_id"] == selected["session_id"]
                     and r["goal_id"] == selected["goal_id"]]
        batch = next((b for b in selected.get("batches", []) if b["id"] == batch_id), None)
        if not batch or not batch.get("values"):
            raise LookupError("该快照没有指定的读数")
        # A later snapshot can carry the same batch unchanged, supersede it,
        # or invalidate its comparison through a corrected baseline.
        latest = max(snapshots, key=lambda r: r["revision"])
        current = next((b for b in review_batches(latest.get("batches", [])) if b["id"] == batch_id), None)
        if not current or current.get("review_note") or current != batch:
            raise ReviewConflict("批次或比较基线已更正，请核对最新快照")
        kind = _KINDS.get(batch.get("kind"), "记录")
        label = f"{experiment['title']} · {batch['label']}（{kind}）"
        version = sha256_text(canonical_json([self.research_id, experiment_id, record_id, label,
                                              selected["revision"], batch])).removeprefix("sha256:")
        if expected and expected != version:
            raise ReviewConflict("批次版本已变化，请重新选择")
        return {
            "title": label, "sha256": version,
            "text": f"实验快照 · 目标 v{selected['revision']}\n" + _batch_description(batch, kind),
        }

    def list(self):
        with closing(self._connect()) as db:
            records = EvidenceStore.get_many(sorted(self._evidence_ids(db)), workdir=self.workdir)
            sources = list(self._batches(db).values())
            rows = db.execute(
                f"SELECT review_id, finding_id, finding_revision, statement_excerpt, source_key, source_title, "
                f"source_version, source_locator, relation, decision, reason, created_at, follow_up_json "
                f"FROM research_finding_reviews WHERE {_SCOPE} ORDER BY sequence DESC", self.scope)
            reviews = [dict(row) for row in rows]
            for review in reviews:
                state = json.loads(review.pop("follow_up_json"))
                if state:
                    review["follow_up"] = {k: state[k] for k in ("session_id", "total", "done", "closed")}
            from .decision_store import DecisionStore
            from .provenance import finding_impacts
            impacts = finding_impacts(db, DecisionStore(tenant_id=self.scope[0], user_id=self.scope[1],
                                      workspace_id=self.scope[2], research_id=self.research_id, workdir=self.workdir))
        # Do not read every PDF when opening a conclusion. Use the ledger's
        # file metadata cache only for previously reviewed sources. The dialog
        # resolves the selected source again before accepting any judgement.
        reviewed = {review["source_key"] for review in reviews}
        with asset_checker(self.workdir) as check:
            for record in records.values():
                key = "evidence:" + record.evidence_id
                status, notice = record.status, ""
                if key in reviewed and status == "active":
                    assets = check(record)
                    codes = {issue["code"] for issue in assets["issues"]}
                    if codes & {"asset_missing", "asset_unreadable", "asset_outside_workspace", "asset_hash_mismatch"}:
                        status, notice = "missing", "原始来源缺失或校验不一致"
                    elif assets["truncated"] or ("asset_verification_pending" in codes
                                                and not self.manager._evidence_doc_id(record)):
                        status, notice = "stale", "来源文件需重新校验"
                sources.append({
                    "key": key, "kind": "evidence", "title": record.title or "未命名证据",
                    "locator": record.locator, "version": record.source_version, "status": status, "notice": notice,
                })
        return {
            "sources": sources, "reviews": reviews, **({"impacts": impacts} if impacts else {}),
            "read_only": self.project.status == "archived" or not self.manager.settings.knowledge_links_active,
        }

    def _source(self, db, key):
        if key.startswith("batch:"):
            item = self._batches(db, key).get(key)
            if item:
                return item
        if key.startswith("evidence:"):
            identifier = key.removeprefix("evidence:")
            if identifier in self._evidence_ids(db):
                reader = HypothesisMap(**self.manager.owner, workdir=self.workdir, settings=self.manager.settings)
                # The list may use cached metadata. Re-read the original only
                # for the selected source, before exposing or acting on a row.
                item = reader.source("evidence", identifier, verify_assets=True)
                return {
                    "key": key, "kind": "evidence", "status": item["status"], "title": item["title"],
                    "version": item.get("source_version", ""), "locator": item["locator"],
                    "content": item["content"], "content_truncated": item.get("content_truncated", False),
                    "notice": item.get("source_notice", ""), "label": item["source_label"],
                }
        raise LookupError("来源不属于当前课题，或已不可用")

    def source(self, key):
        with closing(self._connect()) as db:
            return self._source(db, key)

    def require_current_source(self, db, source):
        """Recheck the scoped identity while holding the journal write lock."""
        source_key = source["key"]
        if source["kind"] == "batch":
            current = self._batches(db, source_key).get(source_key)
            version = current["version"] if current and current["status"] == "active" else None
        else:
            key = source_key.removeprefix("evidence:")
            current = EvidenceStore.get(key, workdir=self.workdir) if key in self._evidence_ids(db) else None
            version = current.source_version if current and current.status == "active" else None
        if not version or version != source["version"]:
            raise ReviewConflict("来源已更正或失效，请重新核对")

    def record(self, finding_id, *, finding_revision, statement_excerpt, source_key, source_version,
               relation, decision, reason, expected_review_id="", request_session_id="", source_line=0):
        if self.project.status == "archived" or not self.manager.settings.knowledge_links_active:
            raise ReviewConflict("课题已归档或未启用知识关联")
        excerpt = statement_excerpt.strip()
        if not excerpt or not reason.strip() or relation not in RELATIONS or decision not in {"keep", "revise", "defer"}:
            raise ValueError("请核对原句、关系、处理意见和理由")
        # Checking an original file can involve substantial I/O. Do that before
        # taking the journal lock, then recheck the live identity under the lock.
        source = self.source(source_key)
        if not source_version or source["version"] != source_version or source["status"] != "active":
            raise ReviewConflict("来源已更正或失效，请重新核对")
        if not source["content"].strip():
            raise ValueError("来源没有可核对的正文")
        follow_up = {}
        if request_session_id:
            from .finding_feedback import start_follow_up
            if decision not in {"revise", "defer"}:
                raise ValueError("仅建议修订或待补充材料可发起退修")
            follow_up = start_follow_up(self, request_session_id, source, source_line)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            project = db.execute(f"SELECT status FROM research_projects WHERE {_SCOPE}", self.scope).fetchone()
            if not project or project["status"] == "archived":
                raise ReviewConflict("课题不可修改")
            finding = db.execute(
                f"SELECT current_revision, statement FROM research_findings WHERE {_SCOPE} AND finding_id=?",
                (*self.scope, finding_id)).fetchone()
            if not finding:
                raise LookupError("结论不属于当前课题")
            if finding["current_revision"] != finding_revision or excerpt not in finding["statement"]:
                raise ReviewConflict("结论版本或原句已变化，请重新核对")
            self.require_current_source(db, source)
            last = db.execute(
                f"SELECT review_id FROM research_finding_reviews WHERE {_SCOPE} AND finding_id=? AND source_key=? "
                "ORDER BY sequence DESC LIMIT 1", (*self.scope, finding_id, source_key)).fetchone()
            if (last["review_id"] if last else "") != expected_review_id:
                raise ReviewConflict("另一条会话已更新复核记录，请刷新后再决定")
            review_id = uuid.uuid4().hex
            db.execute(
                "INSERT INTO research_finding_reviews (review_id, tenant_id, user_id, workspace_id, research_id, "
                "finding_id, finding_revision, statement_excerpt, source_key, source_title, source_version, "
                "source_locator, relation, decision, reason, created_at, follow_up_json) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (review_id, *self.scope, finding_id, finding_revision, excerpt, source_key, source["title"],
                 source_version, source["locator"], relation, decision, reason.strip(), utc_now_iso(), canonical_json(follow_up)),
            )
        return {"review_id": review_id}
