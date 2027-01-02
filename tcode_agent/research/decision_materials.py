"""Resolve selected observations and propagate invalidation, never edit a frozen notebook."""
from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path

from .batches import make_observation, review_batches
from .decision_models import Material
from .decision_schema import SCOPE_WHERE
from .decision_store import Conflict, digest, insert, prior, receipt, require_version, uid
from .models import canonical_json, utc_now_iso
from .notifications import publish_decision, record_change
from .versions import check_input_versions


def unpack(row):
    return {**json.loads(row["payload"]), **{k: row[k] for k in (
        "sequence", "source_type", "source_version", "input_id", "experiment_id", "question_id",
        "supersedes_id", "digest", "captured_at")}}


def _input_closure(db, store, ids):
    """Fetch just the selected inputs, their upstream reviews and correction marks."""
    data, stale = {}, set()
    pending = set(ids)
    seen = set()
    while pending:
        seen.update(pending)
        if len(seen) > 1000:
            raise Conflict("来源链过长，待复核")
        keys, pending = canonical_json(sorted(pending)), set()
        for row in db.execute(f"SELECT * FROM research_decision_inputs WHERE {SCOPE_WHERE} "
                              "AND input_id IN (SELECT value FROM json_each(?))", (*store.scope, keys)):
            item = unpack(row)
            data[row["input_id"]] = item
            pending.update(item.get("depends", ()))
        stale.update(r[0] for r in db.execute(
            f"SELECT supersedes_id FROM research_decision_inputs WHERE {SCOPE_WHERE} AND supersedes_id<>'' "
            "AND supersedes_id IN (SELECT value FROM json_each(?))", (*store.scope, keys)))
        pending.update(r[0] for r in db.execute(
            f"SELECT source_id FROM research_dependencies WHERE {SCOPE_WHERE} AND consumer_type='review' "
            "AND consumer_id IN (SELECT value FROM json_each(?))", (*store.scope, keys)))
        pending.difference_update(seen)
    return data, stale


def materials(db, store, *, through=None, ids=None):
    if ids is not None:
        data, replaced = _input_closure(db, store, ids)
    else:
        rows = db.execute(f"SELECT * FROM research_decision_inputs WHERE {SCOPE_WHERE} AND sequence<=? ORDER BY sequence",
                          (*store.scope, through if through is not None else 2**63 - 1))
        data = {r["input_id"]: unpack(r) for r in rows}
        replaced = set()
    if through is None:
        from .provenance import apply_reviews
        apply_reviews(db, store, data)
    downstream = defaultdict(set)
    revoked = {row[0] for row in db.execute(
        f"SELECT binding_digest FROM research_continuation_ops WHERE {SCOPE_WHERE} AND kind='goal_correction'",
        store.scope)}
    stale = {k for k, value in data.items() if value.get("source_type") == "goal" and
             (value["origin"] in revoked or revoked.intersection(value.get("goal_origins", [])))}
    for key, item in data.items():
        if item["supersedes_id"]:
            stale.add(item["supersedes_id"])
        for source in item.get("depends", []):
            if source not in data:
                stale.add(key)
            downstream[source].add(key)
    stale.update(replaced)
    stale.update(k for k, v in data.items() if v.get("source_issue"))
    pending = list(stale)
    while pending:
        missing = downstream[pending.pop()] - stale
        stale.update(missing)
        pending.extend(missing)
    for key, item in data.items():
        item["stale"] = key in stale
    return data


def public_input(item, *, detail=False):
    batch = item.get("batch") or {}
    summary = {k: item[k] for k in ("input_id", "question_id", "experiment_id", "source_type", "role", "source",
                                    "source_version", "captured_at", "supersedes_id", "depends", "stale",
                                    "independent", "field", "count", "reason", "digest", "sequence",
                                    "source_issue", "source_review") if k in item}
    if batch:
        summary["batch"] = {k: batch[k] for k in ("label", "metric", "conditions", "method", "unit", "mean",
                                                   "kind", "min_repeats", "issues") if k in batch}
        summary["batch"]["count"] = len(batch.get("values", []))
    if detail:
        for k in ("value", "sample_id", "label_version", "goal"):
            if k in item:
                summary[k] = item[k]
        if batch:
            summary["batch"].update(values=batch["values"], sha256=batch.get("sha256"))
    return summary


def _notebook(cmd: Material, session, store):
    source = cmd.goal
    if not session or session.id != source.session_id or session.metadata.get("research_id") != store.research_id:
        raise LookupError("目标不属于当前课题")
    if (session.tenant_id, session.user_id, session.workspace_id) != store.scope[:3] or (
            Path(session.workdir).resolve() != Path(store.workdir).resolve()):
        raise LookupError("目标不属于当前工作区")
    goal = session.metadata.get("goal_mode") or {}
    if goal.get("id") != source.goal_id:
        goal = (session.metadata.get("goal_notebooks") or {}).get(source.goal_id) or {}
    if (goal.get("id") or goal.get("goal_id")) != source.goal_id:
        raise LookupError("未找到指定目标")
    exp = goal.get("experiment") or {}
    if exp and (exp.get("research_id") != store.research_id or
                (cmd.experiment_id and exp.get("experiment_id") != cmd.experiment_id)):
        raise Conflict("目标原实验不同，请先核对归属")
    if not exp and not source.confirm_project:
        raise Conflict("请先确认未绑定目标的课题归属")
    return goal


def _resolved_batch(source, record, batch):
    # Pin the whole baseline chain even when only its last batch was imported.
    by_id = {b["id"]: b for b in record.get("batches", [])}
    origins, seen, current = [], set(), batch
    while current:
        if current["id"] in seen:
            raise Conflict("原批次的基线引用成环，请先核对")
        seen.add(current["id"])
        origins.append(digest([source.session_id, current.get("prior_goal_id") or source.goal_id,
                               current.get("prior_batch_id") or current["id"]]))
        origins.extend(current.get("prior_origins", []))
        if not current.get("baseline_id"):
            break
        current = by_id.get(current["baseline_id"])
        if not current:
            raise Conflict("批次基线缺失，请查看原始目标")
    return dict(batch=batch, origin=origins[0], goal_origins=sorted(set(origins)), goal=dict(
        session_id=source.session_id, goal_id=source.goal_id, batch_id=source.batch_id, record_id=source.record_id,
        revision=record.get("revision", 1), guidance_version=record.get("guidance_version", 0)))


def resolve_goal(cmd, session, store):
    """Resolve references outside the write transaction. Only actual notebook rows can be used."""
    if not cmd.goal:
        return {}
    s = cmd.goal
    if s.record_id:
        with store.transaction() as db:
            exp = store.one(db, "research_experiments", "experiment_id=?", cmd.experiment_id,
                            columns="goal_records_json")
        record = next((r for r in json.loads(exp["goal_records_json"])
                       if r.get("session_id") == s.session_id and r.get("goal_id") == s.goal_id
                       and r.get("id") == s.record_id), None)
        if not record:
            raise LookupError("找不到所选实验快照")
    else:
        record = _notebook(cmd, session, store)
    batches = review_batches(record.get("batches") or [])
    batch = next((b for b in batches if b["id"] == s.batch_id), None)
    if not batch or batch.get("review_note"):
        raise Conflict("批次不存在或已失效，请核对原始目标")
    if batch.get("relative_path"):
        check_input_versions([batch], store.workdir)
    return _resolved_batch(s, record, batch)


def _affected(db, store, stale_ids, reason):
    """Append a review requirement for every still-current dependent decision chain."""
    if not stale_ids:
        return []
    rows = db.execute(f"SELECT * FROM research_route_decisions WHERE {SCOPE_WHERE} ORDER BY sequence DESC",
                      store.scope).fetchall()
    seen, invalidated = set(), []
    for row in rows:
        chain = row["round_key"] or row["question_id"]
        if chain in seen:
            continue
        seen.add(chain)
        body = json.loads(row["body"])
        affected = set(body["input_ids"]) & stale_ids
        if not affected or body.get("quality") == "stale":
            continue
        old = dict(body)
        body.update(quality="stale", phase="review_required", action="REVIEW", action_label="请复核",
                    reason_codes=["evidence_invalidated"], blockers=["evidence_invalidated"],
                    invalidated_ids=sorted(affected), summary=f"原判断待复核。{reason}" if "来源关系" in reason else f"原证据已更正或撤回，原判断待复核。{reason}",
                    previous={"summary": old["summary"]}, review=None, outcome="evidence_invalidated")
        for h in body.get("effects", []):
            h["relation"] = "inconclusive"
        body["input_digest"] = digest([row["input_digest"], sorted(affected), reason])
        saved, _ = store.append_decision(db, kind="invalidate", body=body, input_digest=body["input_digest"],
                                        rules_version=row["rules_version"], **{k: row[k] for k in (
                                            "question_id", "question_revision", "generation", "plan_revision",
                                            "continuation_id", "round_key")})
        if row["continuation_id"]:
            from .execution import revoke
            if store.policy(db)["current_decision_id"] == row["decision_id"]:
                revoke(db, store, "原材料已变化", reset=True)
            db.execute(f"UPDATE research_continuations SET current_decision_id=?,revision=revision+1,"
                       "phase=CASE WHEN phase IN ('user_paused','user_stopped') THEN phase ELSE 'review_required' END,"
                       "updated_at=? WHERE " + SCOPE_WHERE + " AND current_decision_id=?",
                       (saved["decision_id"], utc_now_iso(), *store.scope, row["decision_id"]))
        publish_decision(db, store, saved, title="依据已变化", previous=old)
        invalidated.append(row["decision_id"])
    return invalidated


def _assemble(cmd, resolved, previous):
    data = {k: getattr(cmd, k) for k in ("source", "role", "field", "value", "count", "sample_id", "label_version",
                                         "independent", "reason")}
    data.update(resolved)
    if cmd.batch:
        data["batch"], _ = make_observation(cmd.batch, [], received=set())
    key = data.get("origin") or digest([cmd.kind, cmd.source])
    data.update(origin=key, depends=[])
    if cmd.baseline_id:
        base = previous.get(cmd.baseline_id)
        if not base or not base.get("batch") or base["stale"] or base["origin"] == key:
            raise Conflict("基线不存在、重复或待复核")
        data["depends"].append(cmd.baseline_id)
        data["baseline_id"] = cmd.baseline_id
    if cmd.origin_id:
        original = previous.get(cmd.origin_id)
        if not original or original["stale"] or cmd.kind != "reference":
            raise Conflict("原始观察不可用")
        data["origin"] = original["origin"]
        data["depends"].append(cmd.origin_id)
    if cmd.supersedes_id:
        old = previous.get(cmd.supersedes_id)
        if (not old or old["stale"] or old["source_type"] == "withdraw" or
                (old["experiment_id"], old["question_id"]) != (cmd.experiment_id, cmd.question_id)):
            raise Conflict("原材料不可用或已有更正")
        if cmd.kind != "withdraw" and (old["source_type"] != cmd.kind or
                old.get("batch", {}).get("kind") != data.get("batch", {}).get("kind")):
            raise Conflict("更正不能改变来源类别")
        pending, visited = list(data["depends"]), set()
        while pending:
            ref = pending.pop()
            if ref == cmd.supersedes_id:
                raise Conflict("更正不能依赖自身或下游材料")
            if ref not in visited:
                visited.add(ref)
                pending.extend(previous[ref].get("depends", []))
    return data

def save_material(store, cmd: Material, *, session=None):
    from .questions import check_question
    request = cmd.model_dump()
    store.prepare_write()
    with store.transaction() as db:
        replay = prior(db, store.scope, cmd.operation_id, "material", request)
        if replay is not None:
            return replay
    resolved = resolve_goal(cmd, session, store)
    with store.transaction(write=True) as db:
        replay = prior(db, store.scope, cmd.operation_id, "material", request)
        if replay is not None:
            return replay
        question = store.question(db, cmd.question_id) if cmd.question_id else None
        if cmd.experiment_id:
            store.one(db, "research_experiments", "experiment_id=?", cmd.experiment_id, columns="experiment_id")
        version = question["revision"] if question else (store.policy(db, required=False) or {}).get("revision", 0)
        require_version(version, cmd.expected_revision)
        previous = materials(db, store) if (cmd.baseline_id or cmd.origin_id or cmd.supersedes_id or cmd.goal) else {}
        if cmd.goal and not cmd.goal.record_id and resolved != resolve_live(cmd, session, store):
            raise Conflict("目标资料已改变，请重新选择")
        data = _assemble(cmd, resolved, previous)
        if cmd.goal and any(store.one(db, "research_continuation_ops", "operation_id=?",
                                      "@correction:" + ref, required=False, columns="sequence")
                            for ref in data["goal_origins"]):
            raise Conflict("原目标或基线已有更正，请重新选择有效批次")
        # One batch from several explicit exports remains one observation. Preserve
        # each locator in the operation journal instead of multiplying its sample size.
        source_key = data["origin"] if cmd.goal else digest([cmd.source, cmd.question_id, cmd.experiment_id])
        version_key = "original" if cmd.goal else cmd.source_version
        identity = {k: v for k, v in data.items() if k not in ("goal", "source")}
        if cmd.batch:
            # The browser generates a transport ID for each editor. That ID
            # is not evidence and must not make a re-import a new observation.
            identity["batch"] = {k: v for k, v in data["batch"].items() if k != "id"}
        if cmd.goal:
            identity = {"batch": {k: data["batch"].get(k) for k in (
                "kind", "metric", "unit", "method", "conditions", "values", "min_repeats", "sha256")}}
        fingerprint = digest(identity)
        batch_binding = None
        if cmd.batch:
            batch_key = "@batch:" + digest([cmd.experiment_id, cmd.question_id, cmd.batch.request_id])
            batch_identity = [source_key, version_key, fingerprint, cmd.supersedes_id]
            batch_binding = store.one(db, "research_continuation_ops", "operation_id=?", batch_key,
                                      columns="request_digest", required=False)
            if batch_binding and batch_binding["request_digest"] != digest(batch_identity):
                raise Conflict("同一批次请求号已用于其他材料，请核对原记录")
        existing = store.one(db, "research_decision_inputs", "source_type=? AND source_key=? AND source_version=?",
                             cmd.kind, source_key, version_key, required=False)
        invalidated = []
        if existing:
            if existing["digest"] != fingerprint:
                raise Conflict("材料版本已有其他内容，请明确更正")
            input_id = existing["input_id"]
        else:
            input_id = uid("input")
            insert(db, "research_decision_inputs", store.scope, input_id=input_id,
                   experiment_id=cmd.experiment_id, question_id=cmd.question_id, source_type=cmd.kind,
                   source_key=source_key, source_version=version_key, supersedes_id=cmd.supersedes_id,
                   payload=canonical_json(data), digest=fingerprint, captured_at=utc_now_iso())
            from .provenance import index_inputs
            index_inputs(db, store, data["depends"], ("input", input_id, version_key), "引用" if cmd.origin_id else "对照")
            record_change(db, store, subject_id=input_id, subject_type="decision_input", event_id=input_id,
                          kind="withdrawn" if cmd.kind == "withdraw" else "material_recorded", refs=data["depends"])
            from . import followups
            followups.mark(db, store, qid=cmd.question_id if not cmd.supersedes_id else "")
            if question and cmd.kind == "fact":
                from . import check_experience
                check_experience.observe(db,store,question,input_id)
            if cmd.supersedes_id:
                affected = {k for k, m in materials(db, store).items() if m["stale"]}
                invalidated = _affected(db, store, affected, cmd.reason)
        result = dict(input_id=input_id, digest=fingerprint, source_version=version_key,
                      invalidated=invalidated, duplicate=bool(existing), revision=version)
        if cmd.batch and not batch_binding:
            receipt(db, store.scope, batch_key, "batch_binding", batch_identity, {"input_id": input_id})
        if cmd.goal:
            result["locator"] = resolved["goal"]
        if (question and cmd.intent == "evaluate" and cmd.kind != "withdraw" and not invalidated
                and question["tracking_state"] not in {"resolved", "stopped"}):
            result["decision"] = check_question(db, store, question)
        receipt(db, store.scope, cmd.operation_id, "material", request, result, question_id=cmd.question_id)
        return result


def resolve_live(cmd, session, store):
    """Cheap last check under the writer lock, without opening an artifact."""
    record = _notebook(cmd, session, store)
    s = cmd.goal
    batch = next((b for b in review_batches(record.get("batches") or []) if b["id"] == s.batch_id), None)
    if not batch or batch.get("review_note"):
        raise Conflict("原始批次已失效")
    return _resolved_batch(s, record, batch)


def goal_corrected(session, goal_id, item):
    """When a saved notebook changes, invalidate all copies without editing any experiment."""
    from .config import load_research_settings
    from .decision_store import DecisionStore
    from .store import ResearchEventStore
    subject = (session.metadata or {}).get("research_id")
    if not subject or not item.get("supersedes_id"):
        return []
    settings = load_research_settings()
    if not settings.database_path(session.workdir).is_file():
        return []
    s = DecisionStore(session.tenant_id, session.user_id, session.workspace_id, subject, session.workdir)
    db = ResearchEventStore.read_connection(session.workdir)
    if not db:
        return []
    try:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='research_decision_inputs'").fetchone():
            return []
        if not s.one(db, "research_projects", "1", required=False, columns="research_id"):
            return []
    finally:
        db.close()
    origin = digest([session.id, goal_id, item["supersedes_id"]])
    key = "@correction:" + origin
    with s.transaction(write=True, allow_archived=True) as db:
        if s.one(db, "research_continuation_ops", "operation_id=?", key, columns="sequence", required=False):
            return []
        receipt(db, s.scope, key, "goal_correction", item["id"], {}, binding_digest=origin)
        stale = {k for k, m in materials(db, s).items() if m["stale"]}
        if not stale:
            return []
        record_change(db, s, subject_id=origin, subject_type="decision_input",
                      event_id=key, kind="origin_corrected", refs=sorted(stale))
        return _affected(db, s, stale, "原目标批次或所用基线已更正")
