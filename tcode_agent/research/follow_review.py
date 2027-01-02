"""Re-evaluate only opted-in questions. No tools or inference are called here."""

from __future__ import annotations

import json
import time

from . import followups as follow
from . import (
    history_access,
    history_index,
    history_relations,
    history_science,
    inquiry,
    notifications,
    questions,
)
from .decision_models import Recheck
from .decision_schema import SCOPE_WHERE
from .decision_store import Conflict, digest, insert, require_version, uid
from .history_sources import Reader
from .models import canonical_json, utc_now_iso

MAX_RELATIONS = 24


def _matching(group, candidates, chosen, row):
    matches, rejected = {}, set()
    original = history_science._counts(group)
    prior = json.loads(row["result"]).get("refs", ())
    for src, sequence in candidates:
        if (
            src.subject != group.subject
            or src.derived
            or src.record.get("counter_missing")
        ):
            continue
        values = history_science._counts(src)
        if not values or values[:3] != original[:3] or not values[3]:
            continue
        if history_science.incompatible(src, group):
            rejected.add(src.ident)
            continue
        key = digest([row["generation"], group.ident, src.ref()])
        signature = digest(values)
        # A later copy must not displace the still-readable version that
        # supported the last decision, or move its observation across a lock.
        if signature not in matches or src.ref() in prior:
            matches[signature] = (key, src, sequence)
    if not matches:
        return None, [], bool(rejected)
    if len(matches) == 1:
        return next(iter(matches.values())), [], False
    options = sorted(matches.values(), key=lambda item: item[0])
    signed = digest([o[0] for o in options])
    for key, src, seq in options:
        if chosen.get("id") == key and chosen.get("set") == signed:
            return (key, src, seq), [], False
    return None, options, False


def _counts(row, locked, candidates, limit):
    """No results from an incomplete source set, even if the most recent pair agrees."""
    partial = {
        "status": "waiting",
        "reason": "missing",
        "summary": follow.TITLES["composition"],
    }
    if len(candidates) > MAX_RELATIONS:
        return {
            "status": "review",
            "reason": "coverage",
            "summary": "同一对象有多份记录，尚不能唯一核对。",
        }
    if len(locked) < 2 or not all(history_science._counts(src) for src in locked[:2]):
        return partial
    if history_science.incompatible(*locked[:2]):
        return {
            "status": "review",
            "reason": "incompatible",
            "summary": "原始记录口径不一致，暂不判断。",
        }
    selected, refs, sequences = [], [], []
    choices = json.loads(row["cursor"]).get("selections", {})
    for group in locked[:2]:
        match, options, rejected = _matching(
            group, candidates, choices.get(group.ident, {}), row
        )
        if options:
            if len(options) != 2:
                return {
                    "status": "review",
                    "reason": "ambiguous",
                    "summary": "有多份相互冲突的明细，暂不合并。",
                }

            def label(src):
                _, _, sizes, hits = history_science._counts(src)
                return "、".join(
                    f"{name}组 {hits[name]}/{n}" for name, n in sizes.items()
                )

            ids = [k for k, _, _ in options]
            return {
                "status": "review",
                "reason": "ambiguous",
                "summary": "两份明细的组内正确数不同，暂不合并。",
                "options": [{"id": k, "label": label(src)} for k, src, _ in options],
                "refs": [src.ref() for _, src, _ in options],
                "slot": group.ident,
                "choice_set": digest(ids),
                "selection_digest": digest(
                    [row["revision"], group.ident, row["generation"], ids]
                ),
            }
        if rejected:
            return {
                "status": "review",
                "reason": "incompatible",
                "summary": "分组明细与原记录口径不一致，暂不判断。",
            }
        if not match:
            return partial
        _, source, sequence = match
        refs.append(source.ref())
        sequences.append(sequence)
        selected.append(source)
    if len({r["root"] for r in refs}) < 2 or history_science.incompatible(*selected):
        return {
            "status": "review",
            "reason": "incompatible",
            "summary": "两批结果无法独立比较，暂不判断。",
        }
    card = history_science.grouped(selected + list(locked[2:]))
    if not card:
        return partial
    original, total, weights, before = history_science._counts(selected[0])
    second, count, sizes, after = history_science._counts(selected[1])
    rate, difference = history_science.reweighted(weights, sizes, after, original)
    adjusted = float(rate)
    gap = round(float(difference * 100), 12)
    stable = all(before[k] * sizes[k] == after[k] * weights[k] for k in weights)
    reason = "within_group" if difference else ("mix" if stable else "offset")
    # Indexing can lag the original freeze by minutes or days. A later index
    # row alone must not turn a retrospective check into a prospective one.
    cutoff = json.loads(row["baseline"]).get("locked_at")

    def subsequent(src, sequence):
        if sequence <= limit or not cutoff or not src.observed_at:
            return False
        try:
            return notifications.timestamp(src.observed_at) > cutoff
        except (TypeError, ValueError, OverflowError):
            return False

    basis = (
        "后续明细复核"
        if any(subsequent(src, seq) for src, seq in zip(selected, sequences))
        else "已有明细复核"
    )
    return {
        "status": "review",
        "reason": reason,
        "summary": card["minimum_check"],
        "refs": refs,
        "basis": basis,
        "observed": {
            "adjusted": round(adjusted, 9),
            "points": gap,
            "before": [original, total],
            "after": [second, count],
            "groups": [
                {
                    "name": k,
                    "first": [before[k], weights[k]],
                    "second": [after[k], sizes[k]],
                }
                for k in sorted(weights)
            ],
        },
    }


def _history(db, s, row, h, root, now):
    state = history_index.progress(db, s)
    if (
        not state
        or state["generation"] != h["generation"]
        or state["phase"] not in ("idle", "compare")
    ):
        return None
    # Freeze the first check before looking for corresponding readings.
    # resolve/verify the original references in inquiry.prepare, not the later ones here.
    if inquiry.opted(row) and inquiry.enabled() and not inquiry.current(db, s, row):
        return {"status": "waiting", "reason": "missing"}
    base = json.loads(row["baseline"])
    try:
        with Reader(db, s, h, root, now, background=True) as reader:
            sources = reader.verify(base["refs"])
            limit = base["research_history_sources"]
            grouped = json.loads(row["rule"])["kind"] == "composition"
            links = {}
            for source in sources:
                term = (
                    history_relations.comparison_term(source)
                    if grouped
                    else history_relations.identity(source)
                )
                if term and term not in links:
                    links[term] = history_relations.related(
                        reader, term, domains=h["sources"], limit=MAX_RELATIONS + 1
                    )
            candidates = [item for rows in links.values() for item in rows]
            if grouped:
                result = _counts(row, sources, candidates, limit)
                from . import question_results

                registered = question_results.project(db, s, row, sources, limit)
                if registered and result["reason"] == "missing":
                    return registered
                if (
                    registered
                    and result.get("observed")
                    and result["observed"] != registered["observed"]
                ):
                    return {
                        "status": "review",
                        "reason": "incompatible",
                        "refs": result.get("refs", []),
                        "summary": "后续明细与已批准作业的统计不一致，请先核对两份原件。",
                    }
                return result
            # Natural-language forecasts can only generate a request to look at an original.
            seen = {v for r in base["refs"] for v in (r["root"], r["essence"])}
            for src, seq in candidates:
                ref = src.ref()
                if seq <= limit or seen.intersection((ref["root"], ref["essence"])):
                    continue
                if src.role not in {"report", "observation", "measurement", "failure"}:
                    continue
                if any(
                    a.subject
                    and a.subject == src.subject
                    and a.role == src.role
                    and not history_science.incompatible(a, src)
                    and (
                        a.record.get("metric")
                        and a.record["metric"] == src.record.get("metric")
                        or a.metadata()["topic"] == src.metadata()["topic"]
                    )
                    for a in sources
                ):
                    return {
                        "status": "review",
                        "reason": "new_record",
                        "refs": [ref],
                        "summary": "发现同一对象的后续记录，请查看原件。当前没有可自动判定的条件。",
                    }
            return {
                "status": "waiting",
                "reason": "missing",
                "summary": follow.TITLES["source_changed"],
            }
    except (LookupError, ValueError) as exc:
        from .autonomy import Blocked

        if isinstance(exc, Blocked):
            raise
        return {
            "status": "stale",
            "reason": "invalid",
            "summary": "原件已变化，旧判断已暂停使用。",
        }


def select_evidence(db, s, q, cmd):
    qid = q["question_id"]
    row = follow.get(db, s, qid)
    if not row or row["state"] != "active" or q["tracking_state"] != "tracking":
        raise Conflict("请先核对当前跟踪状态")
    require_version(row["revision"], cmd.follow_revision)
    now = time.time()
    h = follow.authority(s, row)
    from .history_findings import _root

    live = _history(db, s, row, h, _root(), now)
    if (
        not live
        or live.get("selection_digest") != cmd.preview_digest
        or cmd.option_id not in {option["id"] for option in live.get("options", ())}
    ):
        raise Conflict("可选的来源已变化，请重新核对")
    cursor = json.loads(row["cursor"])
    cursor.setdefault("selections", {})[live["slot"]] = {
        "id": cmd.option_id,
        "set": live["choice_set"],
    }
    db.execute(
        f"""UPDATE {follow.TABLE} SET cursor=?, dirty=dirty+1,due=0,claim='',lease_until=0,
        revision=revision+1 WHERE {SCOPE_WHERE} AND question_id=?""",
        (canonical_json(cursor), *s.scope, qid),
    )
    follow.wake.stage(db, "question", s.scope)
    return row["revision"] + 1


def _claim(s, now):
    if not follow.enabled():
        return
    with s.transaction() as db:
        due = follow.next_due(db, s, now)
        if due is None or due > now or not history_access.plan_allows(db, s):
            return
        pending = inquiry.recover_offer(db, s, now)
    if pending:
        inquiry.project_offer(s, pending, now)
        return
    with s.transaction(write=True) as db:
        row = s.one(
            db,
            follow.TABLE,
            f"""state='active' AND dirty>0 AND due<=? AND lease_until<=? {inquiry.eligible_filter()}
                    ORDER BY updated,question_id LIMIT 1""",
            now,
            now,
            required=False,
        )
        if not row or not history_access.plan_allows(db, s):
            return
        q = s.question(db, row["question_id"])
        if (
            q["tracking_state"] not in {"tracking", "snoozed"}
            or q["content_revision"] != row["content_revision"]
        ):
            follow.stop(db, s, q["question_id"])
            return
        until = max(
            notifications.timestamp(q["snoozed_until"]),
            notifications.timestamp(json.loads(q["revisit_when"]).get("review_at")),
        )
        if until > now:
            db.execute(
                f"UPDATE {follow.TABLE} SET due=? WHERE {SCOPE_WHERE} AND question_id=?",
                (until, *s.scope, q["question_id"]),
            )
            return
        claim = uid("follow")
        inquiry.claim(db, s, row, claim, now + 90)
        db.execute(
            f"UPDATE {follow.TABLE} SET claim=?,lease_until=?,updated=? WHERE {SCOPE_WHERE} AND question_id=?",
            (claim, now + 90, now, *s.scope, q["question_id"]),
        )
        return dict(row, claim=claim, lease_until=now + 90)


def _registered(db, s, q):
    # Material submission and the background path share the original input digest and decision ID.
    decision = questions.check_question(db, s, q)
    info = {
        "status": "waiting" if decision["action"] == "REQUEST_INPUT" else "review",
        "summary": decision["summary"],
        "reason": decision["outcome"],
        "decision_id": decision["decision_id"],
    }
    return info, decision["input_digest"]


def _record(db, s, q, row, result, signature, now):
    qid = q["question_id"]
    last = json.loads(row["result"])
    if row["last_digest"] == signature:
        refs = result.get("refs")
        if (
            row["finding_id"]
            and refs
            and refs != last.get("refs")
            and not result.get("reading")
            and not last.get("reading")
        ):
            # The observation and its meaning are unchanged. Keep the signed
            # historical receipt and original decision, but use the currently
            # verified locators for display. Never move a job to another file.
            from .history_findings import _root

            h = follow.authority(s, row, work=True, now=now)
            with Reader(db, s, h, _root(), now, background=True) as reader:
                reader.verify(json.loads(row["baseline"])["refs"])
                reader.verify(refs)
            db.execute(
                f"UPDATE {follow.TABLE} SET result=? WHERE {SCOPE_WHERE} AND question_id=?",
                (canonical_json(dict(last, refs=refs)), *s.scope, qid),
            )
        return
    if row["finding_id"] and result["reason"] != "missing":
        from .question_execution import close

        close(db, s, qid=qid, superseded=True)
    automatic = not result.get("decision_id")
    previous = last.get("summary", "")
    changed = bool(
        previous
        and (last.get("reason"), last.get("observed"))
        != (result.get("reason"), result.get("observed"))
    )
    result.update(previous=previous, change=changed, checked_at=now)
    if automatic and (
        result["status"] in ("review", "stale") or last.get("status") == "review"
    ):
        # Keep derived text scoped to the follow-up. Other consumers (export, delivery,
        # ordinary analysis) see only a generic decision and never inherit history access.
        summary = {
            "waiting": "仍在等待可核对的材料。",
            "stale": "原件已变化，请重新核对。",
        }.get(result["status"], "相关依据已有变化，请打开问题查看本次核对。")
        prior = questions.last_check(db, s, qid)
        body = {
            "phase": "review_required",
            "action": "REVIEW",
            "action_label": "复核",
            "summary": summary,
            "quality": "stale" if result["status"] == "stale" else "unverified",
            "reason_codes": ["follow_review"],
            "outcome": "follow_review",
            "input_ids": [],
            "blockers": [],
            "effects": [],
            "alternatives": [],
            "evidence": [],
            "execution": "not_started",
            "required_information": "",
            "observation": {},
            "input_digest": signature,
        }
        saved, new = s.append_decision(
            db,
            kind="question_check",
            question_id=qid,
            question_revision=q["content_revision"],
            body=body,
            rules_version=follow.VERSION,
            input_digest=signature,
        )
        result["decision_id"] = saved["decision_id"]
        if new:
            from .history_findings import _edges

            if result.get("refs"):
                _edges(
                    db,
                    s,
                    result["refs"],
                    ("decision", saved["decision_id"], str(saved["revision"])),
                )
            if changed or not prior:
                notifications.record_change(
                    db,
                    s,
                    subject_id=saved["decision_id"],
                    subject_type="route_decision",
                    kind="question_check",
                    event_id=saved["decision_id"],
                    reason="follow_review",
                )
                notifications.publish(
                    db,
                    s,
                    {
                        "kind": "withdrawal"
                        if result["status"] == "stale"
                        else "decision",
                        "committed": True,
                        "verified": True,
                        "important": True,
                        "changes_choice": changed,
                        "event_id": saved["decision_id"],
                        "question_id": qid,
                        "decision_id": saved["decision_id"],
                        "reason": "follow_review",
                        "title": "跟踪问题有了新依据"
                        if result["status"] == "review"
                        else "跟踪依据需复核",
                        "summary": summary,
                        "facts": [row["revision"], signature],
                        "original_channel": "follow_review",
                    },
                )
    if result.get("decision_id"):
        note = {
            "history": bool(row["finding_id"]),
            "generation": row["generation"],
            "qid": qid,
            "revision": row["revision"],
            "result": result,
            "evidence": signature,
        }
        subject = digest([qid, row["revision"], result["decision_id"], signature])
        if not s.one(
            db,
            "research_review_notes",
            "kind='follow_review' AND subject=?",
            subject,
            required=False,
        ):
            insert(
                db,
                "research_review_notes",
                s.scope,
                note_id=uid("review"),
                kind="follow_review",
                subject=subject,
                body=canonical_json(note),
                created_at=utc_now_iso(),
            )
    db.execute(
        f"""UPDATE {follow.TABLE} SET last_digest=?,decision_id=?,result=?
                   WHERE {SCOPE_WHERE} AND question_id=?""",
        (
            signature,
            result.get("decision_id", ""),
            canonical_json(result),
            *s.scope,
            qid,
        ),
    )


def advance(control, s, now):
    """Claim under the existing per-owner analysis pass, then compare outside the writer lock."""
    started = time.monotonic()
    row = _claim(s, now)
    if not row:
        from .paper_queries import advance as investigate

        return investigate(control, s, now)
    qid = row["question_id"]
    try:
        h = follow.authority(s, row, now=now, work=True)
        projected = None
        extended = inquiry.opted(row)
        draft = None
        with s.transaction() as db:
            q = s.question(db, qid)
            typed = Recheck.model_validate_json(q["revisit_when"]).type != "manual"
            if h:
                projected = _history(db, s, row, h, control.root, now)
                if projected is None:
                    _release(s, row, now + history_index.YIELD)
                    return
                if extended and inquiry.enabled() and projected["status"] != "stale":
                    draft = inquiry.prepare(db, s, row, h, q, projected, control.root, now)
                    if draft and draft.outcome:
                        projected = draft.outcome
            elif not typed:
                # An explicit manual source watch does not admit project-wide measurements.
                from .decision_materials import materials

                selected = questions.selected_materials(q, materials(db, s))
                if any(m.get("stale") for m in selected):
                    projected = {
                        "status": "stale",
                        "reason": "invalid",
                        "summary": "原件已更正，请核对。",
                    }
                elif any(
                    m["sequence"]
                    > json.loads(row["baseline"])["research_decision_inputs"]
                    for m in selected
                    if m["source_type"] in {"fact", "batch", "paired_count"}
                ):
                    projected = {
                        "status": "review",
                        "reason": "new_record",
                        "summary": "原问题有了新依据，请核对。",
                    }
                else:
                    projected = {
                        "status": "waiting",
                        "reason": "missing",
                        "summary": follow.TITLES["source_changed"],
                    }
        with s.transaction(write=True) as db:
            current = follow.get(db, s, qid)
            if not current or current["claim"] != row["claim"]:
                return
            q = s.question(db, qid)
            if (
                current["dirty"] != row["dirty"]
                or current["revision"] != row["revision"]
                or not history_access.plan_allows(db, s)
                or current["lease_until"] <= now + (time.monotonic() - started)
                or extended and not inquiry.enabled()
            ):
                _unlock(db, s, row, now)
                return
            h = follow.authority(s, row, work=True, now=now)
            if extended and not draft and projected["status"] != "stale":
                _unlock(db, s, row, 0, done=True)
                return
            if typed and (not projected or projected["status"] != "stale"):
                result, signature = _registered(db, s, q)
            else:
                result = projected
                signature = digest(
                    [
                        follow.VERSION,
                        qid,
                        q["content_revision"],
                        result["status"],
                        result["reason"],
                        result.get("observed"),
                        result.get("selection_digest"),
                        sorted(r["essence"] for r in result.get("refs", ())),
                    ]
                )
            if draft and draft.stage == "plan":
                # Lock first. No inferred reading or experiment suggestion before the evidence pass.
                result = {"status": "waiting", "reason": "missing",
                          "summary": follow.TITLES[json.loads(row["rule"])["kind"]]}
                signature = digest([draft.snapshot, "locked"])
            if not draft or draft.stage != "rebuild":
                _record(db, s, q, row, result, signature, now)
            due = inquiry.commit(db, s, row, h, q, draft, now, control.root)
            _unlock(db, s, row, due, done=not due)
        if (
            row["finding_id"]
            and not extended
            and result["reason"] == "missing"
            and json.loads(row["rule"])["kind"] == "composition"
        ):
            from .question_execution import suggest

            suggest(s, qid, now)
    except follow.UNAVAILABLE:
        _release(s, row, now + history_index.RETRY)
        raise


def _unlock(db, s, row, due, *, done=False):
    inquiry.unlock(db, s, row)
    db.execute(
        f"""UPDATE {follow.TABLE} SET claim='',lease_until=0, due=?,
        dirty=CASE WHEN ? THEN 0 ELSE dirty END WHERE {SCOPE_WHERE} AND question_id=? AND claim=?""",
        (due, int(done), *s.scope, row["question_id"], row["claim"]),
    )


def _release(s, row, due):
    with s.transaction(write=True) as db:
        _unlock(db, s, row, due)
