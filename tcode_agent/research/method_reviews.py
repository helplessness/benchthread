"""User-requested blind recalculation and prospective follow-up. Does not submit jobs or install skills."""

from __future__ import annotations

import json
from collections import defaultdict
from typing import Literal

from pydantic import Field

from . import evidence_method as method, provenance, questions
from .decision import ACTION_LABELS
from .decision_materials import materials
from .decision_models import Key, Recheck, Write
from .decision_schema import SCOPE_WHERE
from .decision_store import Conflict, digest, insert, prior, receipt, require_version, uid
from .method_series import FollowUps, applicability
from .models import canonical_json, utc_now_iso

CHOICES = {"sample_details": "逐样本明细", "paired_count": "一个配对计数", "totals": "只看汇总"}
ORIGINS = {"unknown": "来源待核对", "observed": "新实测", "replay": "历史回放", "simulation": "模拟"}
MINIMUM = 6


class Review(Write):
    question_id: Key
    step: Literal["review", "adopt", "skip", "lock", "validate", "draft"]
    review_id: str = Field(default="", max_length=200)
    before: Literal["sample_details", "paired_count", "totals"] | None = None
    data_kind: Literal["unknown", "observed", "replay", "simulation"] = "unknown"
    input_id: str = Field(default="", max_length=200)
    confirm: bool = Field(default=False, strict=True)


def _rule(q):
    return Recheck.model_validate_json(q["revisit_when"])


def _key(q):
    return digest([method.VERSION, q["question_id"], q["content_revision"]])


def _get(db, s, stage, key):
    item = s.one(db, "research_review_notes", "kind=? AND subject=?", "method_" + stage, key, required=False)
    if item:
        return dict(note_id=item["note_id"], created_at=item["created_at"], **json.loads(item["body"]))


def _record(db, s, stage, key, **body):
    if _get(db, s, stage, key):
        raise Conflict("本阶段已记录，请查看最新状态")
    note_id, now = uid("review"), utc_now_iso()
    insert(
        db,
        "research_review_notes",
        s.scope,
        note_id=note_id,
        kind="method_" + stage,
        subject=key,
        body=canonical_json(body),
        created_at=now,
    )
    return dict(note_id=note_id, created_at=now, **body)


def _opinion(q, data):
    return method.inspect(_rule(q), questions.selected_materials(q, data))


def _review(db, s, q, data):
    # No prior response, decision or user preference is visible to the first pass.
    opinion = _opinion(q, data)
    identity = _key(q)
    subject = digest([identity, opinion])
    sealed = _get(db, s, "opinion", subject)
    if not sealed:
        sealed = _record(db, s, "opinion", subject, opinion=opinion, signature=subject)
        provenance.index_inputs(db, s, opinion["inputs"], ("method_review", sealed["note_id"], 1), "独立复算")
    original = questions.last_check(db, s, q["question_id"])
    if not original:
        raise Conflict("还没有可核对的原判断")
    view = questions.decision_view(original)
    prior_ids = set(view["input_ids"])
    compared = view["question_revision"] == q["content_revision"] and prior_ids == set(opinion["inputs"])
    scope = digest([subject, view["decision_id"]])
    return _get(db, s, "comparison", scope) or _record(
        db,
        s,
        "comparison",
        scope,
        question_id=q["question_id"],
        identity=identity,
        review_id=sealed["note_id"],
        sealed_at=sealed["created_at"],
        opinion=opinion,
        action_label=ACTION_LABELS[opinion["action"]],
        original=view["summary"],
        decision_id=view["decision_id"],
        result=("changed" if not compared else "agree" if view["action"] == opinion["action"] else "disagree"),
        comparable=compared,
        authority="review_only",
        verified_effect=False,
    )


def _latest(db, s, q):
    row = s.one(
        db,
        "research_review_notes",
        "kind='method_comparison' AND json_extract(body,'$.identity')=? ORDER BY sequence DESC LIMIT 1",
        _key(q),
        required=False,
    )
    return (
        dict(note_id=row["note_id"], created_at=row["created_at"], **json.loads(row["body"])) if row else None
    )


def _adopt(db, s, q, data, cmd):
    review = _latest(db, s, q)
    current = questions.last_check(db, s, cmd.question_id)
    if (
        not review
        or review["note_id"] != cmd.review_id
        or review["opinion"] != _opinion(q, data)
        or not current
        or current["decision_id"] != review["decision_id"]
    ):
        raise Conflict("判断或原件已变更，请重新复算")
    if cmd.step == "adopt" and (
        not review["opinion"]["eligible"] or review["result"] != "agree" or not cmd.before
    ):
        raise Conflict("不符合候选方法的适用条件")
    rule = _rule(q)
    if cmd.step == "adopt" and any(
        m.get("sample_id") == rule.sample_id and m["source_type"] == "paired_count" for m in data.values()
    ):
        raise Conflict("已经接触过这批结果，不能再登记为事前检验")
    kinds = {"sample_details": 2 * sum(g.n for g in rule.groups), "paired_count": 1, "totals": 0}
    return _record(
        db,
        s,
        "trial",
        _key(q),
        version=method.VERSION,
        question_id=q["question_id"],
        review=review["note_id"],
        decision_id=current["decision_id"],
        delivered=True,
        adopted=cmd.step == "adopt",
        applicable=review["opinion"]["eligible"],
        data_kind=cmd.data_kind,
        before=cmd.before,
        before_values=kinds.get(cmd.before),
        design=method.design(rule),
        family=method.signature(rule),
        check="paired_count" if cmd.step == "adopt" else "",
        cursor=max((m["sequence"] for m in data.values()), default=0),
    )


def _single(q, rows):
    opinion = _opinion(q, rows)
    if len(opinion["inputs"]) == 1 and "count" in opinion and opinion["action"] in ("STOP", "CONTINUE"):
        value = rows[opinion["inputs"][0]]
        if not value["stale"] and not value["depends"] and not value["supersedes_id"]:
            return value, opinion
    return None, None


def _lock(db, s, q, trial, data, cmd):
    if not trial or not trial["adopted"]:
        raise Conflict("尚未登记采用的方法")
    v, opinion = _single(q, data)
    if (
        not v
        or cmd.input_id != v["input_id"]
        or v["sequence"] <= trial["cursor"]
        or v["question_id"] != q["question_id"]
    ):
        raise Conflict("请先核对采用方法后取得的一条新计数")
    decision = questions.last_check(db, s, q["question_id"])
    body = questions.decision_view(decision)
    if body["input_ids"] != [v["input_id"]] or body["action"] != opinion["action"]:
        raise Conflict("请先根据当前材料复查问题，核对结论分歧")
    high = db.execute(f"SELECT max(sequence) FROM research_questions WHERE {SCOPE_WHERE}", s.scope).fetchone()[
        0
    ]
    return _record(
        db,
        s,
        "prediction",
        _key(q),
        decision_id=decision["decision_id"],
        input_id=v["input_id"],
        evidence=opinion["evidence"],
        count=v["count"],
        expected=opinion["action"],
        values=1,
        changed=trial["before"] != "paired_count",
        question_cursor=high,
        cursor=max(x["sequence"] for x in data.values()),
    )


def _valid_primary(q, locked, data):
    m, opinion = _single(q, data)
    return bool(
        m and locked and locked["input_id"] == m["input_id"] and locked["evidence"] == opinion["evidence"]
    )


def _holdout(db, s, trial, locked, data, *, index=None):
    """The first eligible follow-up remains binding, including a failure or subsequent correction."""
    index = index or FollowUps(db, s, data)
    found = index.eligible(trial, locked)
    if not found:
        return None
    q, rule, row = found
    source = data[locked["input_id"]]
    review = row.get("source_review") or {}
    if (
        q["content_revision"] != 1
        or q["tracking_state"] == "stopped"
        or provenance._common(row, source)
        or (review and (review["relation"] != "independent" or review["source_id"] != source["input_id"]))
    ):
        return None
    actual, opinion = _single(q, index.related(q))
    if not actual or actual["input_id"] != row["input_id"]:
        return None
    return dict(
        question_id=q["question_id"],
        input_id=row["input_id"],
        source=row["source"],
        source_version=row["source_version"],
        outcome=opinion["action"],
        evidence=opinion["evidence"],
        family=method.signature(rule),
        sample=rule.sample_id,
    )


def _validate(db, s, q, trial, locked, data, cmd):
    if not trial or not trial["adopted"] or not _valid_primary(q, locked, data):
        raise Conflict("请先锁定原判断并核对依据")
    candidate = _holdout(db, s, trial, locked, data)
    if not candidate or cmd.input_id != candidate["input_id"]:
        raise Conflict("未找到符合条件的新独立批次，或来源已经变化")
    if cmd.data_kind != trial["data_kind"]:
        raise Conflict("两次记录的材料类别不一致")
    passed = candidate["outcome"] == locked["expected"]
    saved = _record(
        db,
        s,
        "transfer",
        _key(q),
        data_kind=trial["data_kind"],
        holdout=candidate,
        question_id=q["question_id"],
        author=s.user_id,
        independence="user_checked",
        passed=passed,
        changed=locked["changed"],
        requested_values=locked["values"],
        before_values=trial["before_values"],
        prediction=locked["note_id"],
        verified_effect=False,
    )
    provenance.index_inputs(
        db, s, [locked["input_id"], candidate["input_id"]], ("method_review", saved["note_id"], 1), "新批次核对"
    )
    return saved


def _summary(db, s, data, *, current_rule=None):
    """Only quantify the number of requested entries, never infer gain in scientific accuracy."""
    counts = dict(
        verified=0,
        failed=0,
        unresolved=0,
        inactive=0,
        declined=0,
        inapplicable=0,
        simulation=0,
        replay=0,
        unknown=0,
        reused=0,
        unchanged=0,
        reported_failure=0,
    )
    families, designs, origins, samples = set(), set(), set(), set()
    groups = defaultdict(list)
    index = None
    rows = db.execute(
        f"SELECT subject,body FROM research_review_notes WHERE {SCOPE_WHERE} "
        "AND kind='method_trial' ORDER BY sequence",
        s.scope,
    )
    for record in rows:
        key, trial = record["subject"], json.loads(record["body"])
        if trial["version"] != method.VERSION:
            continue
        if not trial["applicable"] or not trial["adopted"]:
            counts["inapplicable" if not trial["applicable"] else "declined"] += 1
            continue
        if trial["data_kind"] != "observed":
            counts[trial["data_kind"]] += 1
            continue
        locked = _get(db, s, "prediction", key)
        result = _get(db, s, "transfer", key)
        if not result or not locked:
            counts["unresolved"] += 1
            continue
        index = index or FollowUps(db, s, data)
        q = index.latest.get(trial["question_id"])
        if (
            not q
            or q["tracking_state"] == "stopped"
            or _key(q) != key
            or not _valid_primary(q, locked, index.related(q))
            or _holdout(db, s, trial, locked, data, index=index) != result["holdout"]
        ):
            counts["inactive"] += 1
            continue
        if not result["passed"]:
            counts["failed"] += 1
            continue
        if index.negative.intersection({q["question_id"], result["holdout"]["question_id"]}):
            counts["reported_failure"] += 1
            continue
        if trial["before"] != "sample_details" or not result["changed"]:
            counts["unchanged"] += 1
            continue
        ids = [locked["input_id"], result["holdout"]["input_id"]]
        new_origins = {data[i]["origin"] for i in ids}
        new_samples = {data[i]["sample_id"] for i in ids}
        new_families = {trial["family"], result["holdout"]["family"]}
        if families & new_families or origins & new_origins or samples & new_samples:
            counts["reused"] += 1
            continue
        origins.update(new_origins)
        samples.update(new_samples)
        families.update(new_families)
        designs.add(trial["design"])
        counts["verified"] += 1
        groups[applicability(_rule(q))].append((trial["design"], result["note_id"], trial["before_values"] - 1))
    stable = not any(counts[k] for k in ("failed", "inactive", "unresolved", "reported_failure"))
    selected = groups.get(applicability(current_rule), []) if current_rule else []
    refs = [key for _, key, _ in selected]
    matching = len({design for design, _, _ in selected})
    return dict(
        **counts,
        designs=len(designs),
        matching=len(refs),
        matching_designs=matching,
        fewer_values=sum(n for _, _, n in selected),
        can_draft=stable and len(refs) >= 3 and matching >= 2,
        repeatable=stable and len(refs) >= MINIMUM and matching >= 3,
        refs=refs,
        minimum=MINIMUM,
        scientific_gain=False,
    )


def _draft(db, s, summary):
    if not summary["can_draft"]:
        raise Conflict("新批次验证仍不足，或有待复核的失败记录")
    subject = digest([method.VERSION, summary["refs"]])
    saved = _get(db, s, "draft", subject)
    if saved:
        return saved
    # Deliberately no executable body, tool identifier, file path, permissions, or deployment hook.
    return _record(
        db,
        s,
        "draft",
        subject,
        version=method.VERSION,
        kind="workflow_outline",
        state="review_only",
        title="配对计数的最小复核",
        basis=summary["refs"],
        scope="同批、同标签、分组互斥的门槛筛选",
        steps=[
            "先用汇总计算 A 错且 B 对的可能范围，范围已足够就停止补数。",
            "跨过门槛时只请求一个可追溯的配对计数，出现冲突就复核原件。",
            "保存判断与适用范围，先锁定判断，再用新批次检验。",
        ],
        stop="若版本不同、复核失败或存在重叠，停止套用并核查来源。",
        executable=False,
        installed=False,
    )


def view(s, question_id):
    from . import check_experience
    with s.transaction(review=True) as db:
        q = s.question(db, question_id)
        key = _key(q)
        data = materials(db, s)
        review = _latest(db, s, q)
        trial, locked, result = (_get(db, s, phase, key) for phase in ("trial", "prediction", "transfer"))
        current = questions.last_check(db, s, question_id)
        ready, holdout, retired = None, None, False
        if review:
            review["current"] = bool(
                current
                and current["decision_id"] == review["decision_id"]
                and _opinion(q, data) == review["opinion"]
            )
        if trial and trial["adopted"]:
            if not locked:
                row, opinion = _single(q, data)
                if row and row["sequence"] > trial["cursor"] and row["question_id"] == q["question_id"]:
                    ready = dict(
                        input_id=row["input_id"],
                        source=row["source"],
                        count=row["count"],
                        expected=ACTION_LABELS[opinion["action"]],
                    )
            elif _valid_primary(q, locked, data):
                holdout = _holdout(db, s, trial, locked, data)
                if result and result["holdout"] != holdout:
                    retired = True
            else:
                retired = True
        summary = _summary(db, s, data, current_rule=_rule(q))
        # The recommendation is strictly a data-entry shortcut for a matching task.
        # It cannot change the scientific answer or cause an automatic method delivery.
        recommend = bool(
            summary["repeatable"]
            and not trial
            and q["tracking_state"] == "tracking"
            and _opinion(q, data)["eligible"]
        )
        draft = (
            _get(db, s, "draft", digest([method.VERSION, summary["refs"]])) if summary["can_draft"] else None
        )
        return dict(
            name=method.NAME,
            version=method.VERSION,
            revision=q["revision"],
            review=review,
            before=CHOICES,
            origins=ORIGINS,
            trial=trial,
            locked=locked,
            result=result,
            ready=ready,
            retired=retired,
            holdout=holdout,
            summary=summary,
            recommend=recommend,
            check_experience=check_experience.summary(db,s,q,data),
            draft=draft,
        )


def run(s, cmd: Review):
    from .decision_service import DecisionService

    DecisionService(**s.owner, research_id=s.research_id).require()
    if not cmd.confirm:
        raise PermissionError("请确认本次复核操作")
    req = cmd.model_dump()
    with s.transaction(write=True) as db:
        replay = prior(db, s.scope, cmd.operation_id, "method_check", req)
        if replay:
            return replay
        q = s.question(db, cmd.question_id)
        key = _key(q)
        require_version(q["revision"], cmd.expected_revision)
        if q["tracking_state"] != "tracking":
            raise Conflict("当前问题未在跟踪")
        data = materials(db, s)
        trial = _get(db, s, "trial", key)
        if cmd.step == "review":
            result = _review(db, s, q, data)
        elif cmd.step in ("adopt", "skip"):
            result = _adopt(db, s, q, data, cmd)
        elif cmd.step == "lock":
            result = _lock(db, s, q, trial, data, cmd)
        elif cmd.step == "validate":
            result = _validate(db, s, q, trial, _get(db, s, "prediction", key), data, cmd)
        else:
            result = _draft(db, s, _summary(db, s, data, current_rule=_rule(q)))
        body = dict(step=cmd.step, record=result)
        if cmd.step in ("adopt", "skip", "validate"):
            stage = {
                "adopt": "adopt",
                "skip": "not_adopted",
                "validate": "validation_passed" if result.get("passed") else "validation_failed",
            }[cmd.step]
            body["method_event"] = dict(
                stage=stage,
                decision_id=(trial or result)["decision_id"],
                rules_version=method.VERSION,
                note=ORIGINS[(trial or result)["data_kind"]] + " · " + method.NAME,
                recorded_at=result["created_at"],
                efficacy_verified=False,
            )
        receipt(
            db,
            s.scope,
            cmd.operation_id,
            "method_check",
            req,
            body,
            question_id=cmd.question_id,
            decision_id=(trial or result).get("decision_id", ""),
        )
        return body
