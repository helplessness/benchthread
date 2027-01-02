"""Permission-checked, read-only views of the latest decision and bounded, sealed history."""

from __future__ import annotations

import json
import time

from . import followups, history_access, history_findings, inquiry, inquiry_memory
from .decision_schema import SCOPE_WHERE
from .decision_store import Conflict
from .history_sources import Reader
from .schema import schema_version

_STAGE = {
    "plan": "记录预测",
    "evidence": "核对原件",
    "challenge": "交叉核对",
    "revision": "修订核对",
    "return": "再次核对",
}
_REASON = {
    "locked": ("已记录要区分的解释", "先查已有的分组结果和口径。"),
    "cross_check": ("正在交叉核对", "对照原件查找可能改变判断的反例。"),
    "revision": ("还需核对一处差异", "在原频率和额度允许后，只再核对一次。"),
    "no_progress": ("暂时没有新依据", "等可核对的原件有实质变化后再看。"),
    "no_check": ("没有能改变判断的检查", "等出现能区分两种解释的记录。"),
    "missing": ("缺少可比读数", "等有分组正确数和分母再判断。"),
    "scope": ("当前范围内无法继续核对", "等授权范围内出现可用的原始读数。"),
    "new_record": ("找到新的相关记录", "先对照两份原件的适用条件。"),
    "coverage": ("关键依据未能全部对齐", "需要能同时核对正反材料的记录。"),
    "counter": ("有反例，暂缓判断", "先核对反例是否适用，不据此归因。"),
    "incompatible": ("记录口径或读数有冲突", "先核对标签、样本范围和分母。"),
    "ambiguous": ("同一批次有不同读数", "先确认哪一份是有效版本。"),
    "needs_consent": ("分组结果仍待核对", "你同意后才会统计。"),
    "rejected": ("本次计算已拒绝", "不会再次请求同一项计算，等有可用的分组读数再看。"),
    "deferred": ("本次计算已暂缓", "可在原执行卡中重新查看，不会自动执行。"),
    "withdrawn_offer": ("本次申请已失效", "若仍需要核对，请先查看最新范围。"),
    "submitted": ("等待本次计算的回执", "仅核对已同意的作业，不追加计算。"),
    "job_failed": ("计算未产生可用读数", "保留原判断，等待可核对的结果。"),
    "review_disabled": ("交叉核对已暂停", "服务恢复后才能继续。"),
    "preview_unavailable": (
        "还不能发起这项计算",
        "请先核对可用范围，计算前仍需你单独同意。",
    ),
    "source_changed": ("依据已变化", "等更新后的原件重新核对。"),
    "withdrawn": ("此前的反例已更正或撤回", "需要新的可比依据，旧判断已暂停使用。"),
    "unresolved": ("交叉核对仍有疑点", "等可区分的记录，不据此归因。"),
    "decision_mismatch": ("交叉核对未达成一致", "检查建议与原件冲突，先保留两种解释。"),
    "invalid_output": ("未能核对模型回复", "本次不采用，等新的可核对依据。"),
    "invalid_reference": ("原件引用没有对齐", "本次不采用，等能同时核实的依据。"),
    "missing_counter": ("交叉核对遗漏反例", "保留反例，不据此归因。"),
    "missing_prediction": ("检查缺少可区分的预期", "本次不采用，等有可核对的依据。"),
    "already_checked": ("这组材料已核对过", "不重复请求，等出现新的反证或更正。"),
    "result_withheld": ("本次结果未采用", "核对期间设置或原件有变化。"),
    "result_lost": ("已对账，未能取回分析结果", "不会自动重发，等新的相关依据。"),
    "receipt_unknown": ("模型回执尚未确认", "只核对原请求，不重复发送。"),
    "price_unknown": ("价格未知，分析已暂停", "等可核实价格和额度后再检查。"),
    "model_unavailable": ("模型暂不可用", "服务恢复后再检查，不改变当前判断。"),
    "history_interval": ("还没到下一次分析时间", "达到原有频率间隔后再核对。"),
    "unbounded_request": (
        "当前窗口放不下必要依据",
        "不会只看一方材料，等请求上限允许。",
    ),
    "output_limit": ("输出上限不足", "等额度允许完整核对。"),
    "angle_limit": ("相同方向已达到分析上限", "不重复请求，等待新的可比依据。"),
    "counter_missing": ("无法完整核对反例", "等能同时查看正反材料时再判断。"),
    "source_restricted": (
        "部分依据不可用于模型核对",
        "本次不发送，等范围内有可用依据。",
    ),
    "abstained": ("原件不足以区分解释", "等有可比记录再核对。"),
}
_BUDGET = ("本期可用额度不足", "等额度恢复后再核对。")
_HOLD = ("目前无法区分解释", "保留问题，等相关记录发生实质变化。")
_RESERVE = {"selected", "reserved", "submitted", "unknown", "withheld", "stale"}
_LABEL = {"chat": "研究对话", "project": "课题记录", "knowledge": "知识页"}


def _observation(result):
    obs = result["observed"]
    difference = obs["points"]
    label = "持平"
    if difference:
        gap = f"{abs(difference):.2f}".rstrip("0").rstrip(".")
        label = (
            ("低 " if difference < 0 else "高 ")
            + (gap if gap != "0" else "不到 0.01")
            + " 个百分点"
        )
    if result["reason"] == "mix":
        return (
            "按相同构成比较，组内表现不变",
            "差异与样本构成变化一致，先核对抽样，暂缓重训。",
        )
    if result["reason"] == "offset":
        return "总体持平，但各组变化相互抵消", "先分别核对各组，保留多种解释。"
    return (
        f"按相同构成比较，准确率仍{label}",
        "构成变化无法解释全部差距。先核对标签版本和组内表现。",
    )


def phrasing(reason, result):
    if reason == "method_check":
        return "需要先核对比较方法", "已有记录能否对齐，决定下一步是否值得计算。"
    if result.get("observed") and reason == result["reason"]:
        return _observation(result)
    if (
        reason.endswith("_limit")
        and reason not in _REASON
        or reason in {"budget", "exhausted"}
    ):
        return _BUDGET
    if reason in {"unavailable", "unreachable", "provider_error"}:
        reason = "model_unavailable"
    if reason in {"interval", "cooldown", "outside_window"}:
        reason = "history_interval"
    if reason == "awaiting_receipt":
        reason = "receipt_unknown"
    return _REASON.get(reason, _HOLD)


def current(db, s, row, latest, paused):
    if not (inquiry.enabled() and followups.enabled(20) and inquiry.opted(row)):
        return {}
    run = inquiry.current(db, s, row)
    if not run:
        return {}
    packet = json.loads(run["projection"])
    reason, phase = run["reason"], run["phase"]
    if phase == "decision":
        from .execution import OFFERS

        offer = s.one(
            db,
            OFFERS,
            "generation=0 AND json_extract(specification,'$.question_id')=? "
            "AND json_extract(specification,'$.follow_revision')=? "
            "ORDER BY sequence DESC LIMIT 1",
            row["question_id"],
            row["revision"],
            required=False,
        )
        if offer:
            state = offer["state"]
            if state in {"rejected", "deferred"}:
                phase, reason = "waiting", state
            elif state == "withdrawn" or (
                state == "pending"
                and json.loads(offer["specification"])["expires"] <= time.time()
            ):
                phase, reason = "waiting", "withdrawn_offer"
            elif state in {"failed", "cancelled", "void"}:
                phase, reason = "waiting", "job_failed"
            elif state not in {"pending", "waiting_goal"}:
                phase, reason = "running", "submitted"
    title, next_step = phrasing(reason, latest)
    observation = latest.get("observed")
    basis = latest.get("basis", "")
    if observation:
        basis = f"按第一批比例复算为 {observation['adjusted']:.2%}。"
    elif phase == "next":
        locked = inquiry.step(db, s, run)
        next_step = next(
            (
                d["check"] + "。"
                for d in json.loads(locked["prediction"])["directions"]
                if d["key"] == locked["direction"]
            ),
            next_step,
        )
    elif packet.get("observation") in ("counter", "incompatible", "ambiguous"):
        observation_reason = packet["observation"]
        if reason in {"unresolved", "scope"}:
            title = _REASON[observation_reason][0]
        if reason != observation_reason:
            basis = (
                latest.get("basis")
                or {
                    "counter": "有一份反例的适用范围还没核实。",
                    "incompatible": "样本、标签或单位没有对齐。",
                    "ambiguous": "同一批次的分组记录不一致。",
                }[observation_reason]
            )
        if (
            reason in {"unresolved", "scope", "incompatible"}
            and observation_reason == "incompatible"
            and latest.get("basis")
        ):
            next_step = "先在相同条件下核对已有记录，再决定是否改变判断。"
    elif reason == "needs_consent":
        basis = "仅凭总分，无法分清是样本占比变化还是组内表现改变。"
    elif reason == "unresolved" and latest.get("reason") == "new_record":
        basis = "找到了同一对象的记录，还不能判定是否支持原预测。"
    elif (
        reason in ("no_progress", "missing")
        and json.loads(row["rule"])["kind"] == "composition"
    ):
        basis = "现有汇总缺少可核对的分组正确数或分母。"
    if paused:
        title, next_step, reason, phase = (
            "持续跟踪已暂停",
            "恢复后先核对原件是否仍然有效。",
            "paused",
            "paused",
        )
    elif packet["stage"] in {"challenge", "revision"} and not inquiry.enabled(
        model=True
    ):
        title, next_step = _REASON["review_disabled"]
        reason, phase = "review_disabled", "paused"
    counters = packet.get("opposition") or {}
    capabilities = {}
    if schema_version(db) >= 34:
        from . import paper_queries
        capabilities["report_available"] = followups.enabled(24)
        if paper_queries.enabled(db) and (batch := paper_queries.last(db, s, run)):
            capabilities["investigation_version"] = paper_queries._action_binding(batch)
            if (not paused and batch["state"] in {"sealed", "deferred"}
                and json.loads(batch["outcome"]).get("disposition") == "disputed"):
                try:
                    paper_queries._current(db, s, batch, time.time())
                except followups.UNAVAILABLE:
                    pass
                else:
                    capabilities["investigation_disputed"] = True
                    next_step = "先核对反例和适用范围。"
    supplement = None
    if not paused and followups.enabled(23) and schema_version(db) >= 34:
        from .analysis_methods import reading

        try:
            now = time.time()
            supplement = reading(db, s, row, followups.authority(s, row, now=now), run, now)
        except followups.UNAVAILABLE:
            supplement = None
        if supplement:
            title, basis = supplement["headline"], supplement["summary"]
            next_step = "对照原预测，先核实结果适用范围。"
    return {
        "inquiry": {
            **capabilities,
            **({"analysis": supplement} if supplement else {}),
            "revision": run["revision"],
            "phase": phase,
            "change": title,
            "basis": basis,
            "counter": len(counters.get("refs", [])),
            "next": next_step,
            "stop_reason": reason,
            "resume_when": next_step
            if phase in {"waiting", "paused", "unknown"}
            else "",
            "as_of": run["updated"],
            "through": run["turn"],
            "references": len(packet["packet"]["refs"]),
        }
    }


def _bind(db, s, qid, revision, now):
    if schema_version(db) < 33 or not inquiry.enabled() or not followups.enabled(20):
        raise LookupError()
    row = followups.get(db, s, qid)
    if (
        not inquiry.opted(row)
        or row["state"] != "active"
        or row["revision"] != revision
    ):
        raise LookupError()
    h = followups.authority(s, row, now=now)
    followups._verify(db, s, row, h, now)
    run = inquiry.current(db, s, row)
    if not run or row["dirty"] and run["phase"] != "next":
        raise Conflict("依据已变化，请刷新原问题")
    return h, run, row


def _record(db, s, reader, row, step):
    header = {
        "position": step["position"],
        "stage": _STAGE[step["stage"]],
        "created": step["created"],
    }
    try:
        packet = json.loads(step["refs"])
        items = inquiry_memory.verify(reader, packet)
        body = json.loads(step["result"])
        result = body.get("outcome", {})
        if result.get("reading"):
            from .question_results import verified

            verified(db, s, row, result["reading"])
        if step["state"] == "withheld":
            raise LookupError()
    except followups.UNAVAILABLE:
        return dict(header, unavailable=True)
    prediction = json.loads(step["prediction"])
    selected = next(
        (d for d in prediction["directions"] if d["key"] == step["direction"]), {}
    )
    title, next_step = phrasing(body["reason"], result)
    comparison = body.get("comparison")
    interpretation = ""
    if comparison:
        when = {
            "archive": "用已有记录复算",
            "later": "用封存后到达的明细核对",
            "approved": "用这次同意的计算结果核对",
        }[comparison["timing"]]
        meaning = {
            "stable": "各组表现不变，符合样本构成变化的预期",
            "residual": "仍有差异，单靠样本构成变化解释不了",
            "offset": "各组变化抵消，只看总体会漏掉差异",
        }[comparison["value"]]
        interpretation = f"{when}，{meaning}。"
        if comparison["revised"]:
            interpretation += "这次读数改变了首次判断。"
    sources = [
        {
            "index": i,
            "label": _LABEL[src.domain],
            "counter": src.ident in body["counter"],
            "version": src.version,
            "archived": src.ident in packet.get("proofs", {}),
        }
        for i, src in enumerate(items, 1)
    ]
    return dict(
        header,
        change=title,
        next=next_step,
        check=selected.get("check", ""),
        outcomes=selected.get("outcomes", []),
        stop=selected.get("stop", ""),
        branches=prediction.get("branches", []),
        relations=prediction.get("relations", []),
        sources=sources,
        sealed=step["sealed"],
        reviewed=bool(body.get("review")),
        reason=body["reason"],
        observed=result.get("observed"),
        changed=bool(comparison and comparison.get("revised")),
        interpretation=interpretation,
        audit={
            "revision": step["stage"] == "revision",
            "passed": body.get("review", {}).get("passed"),
            "issue": body.get("review", {}).get("verdict", ""),
            "charged_request": bool(
                step["request_id"] and step["state"] not in _RESERVE
            ),
        },
    )


def page(s, qid, *, revision, before=0, through=0, limit=6):
    now = time.time()
    if not 1 <= limit <= 12:
        raise ValueError("本页条数无效")
    with s.transaction() as db:
        h, run, row = _bind(db, s, qid, revision, now)
        through = through or run["turn"]
        if not 1 <= through <= run["turn"] or not 0 <= before <= through:
            raise Conflict("历史范围已变化，请重新打开")
        steps = db.execute(
            f"SELECT * FROM {inquiry.STEPS} WHERE {SCOPE_WHERE} AND run_id=? "
            "AND position<? ORDER BY position DESC LIMIT ?",
            (*s.scope, run["run_id"], before or through + 1, limit + 1),
        ).fetchall()
        with Reader(db, s, h, history_findings._root(), now) as reader:
            records = [_record(db, s, reader, row, item) for item in steps[:limit]]
        history_access.current(s, expected=h["generation"])
        from .paper_queries import details

        return {
            **details(db, s, h, run, now),
            "through": through,
            "items": records,
            "before": records[-1]["position"] if len(steps) > limit else 0,
        }


def source(s, qid, position, index, *, revision):
    now = time.time()
    with s.transaction() as db:
        h, run, row = _bind(db, s, qid, revision, now)
        if not (0 < position <= run["turn"] and 1 <= index <= inquiry_memory.MAX_LOCAL):
            raise LookupError()
        step = inquiry.step(db, s, run, position)
        packet = json.loads(step["refs"])
        with Reader(db, s, h, history_findings._root(), now) as reader:
            if _record(db, s, reader, row, step).get("unavailable"):
                raise LookupError()
            items = inquiry_memory.verify(reader, packet)
            if index > len(items):
                raise LookupError()
            original = items[index - 1]
            aggregate = ""
            if original.ident in packet.get("proofs", {}):
                src, _, rejected = inquiry_memory.archive(db, s, original)
                if src is not original and not rejected:
                    aggregate = src.text
            history_access.current(s, expected=h["generation"])
            return {
                "version": original.version,
                "domain": original.domain,
                "kind": original.role,
                "text": original.text,
                "aggregate": aggregate,
            }


def notice(db, store, item, now, *, brief=False):
    """Validate before delivery. Derived text is available to an explicit in-app brief only."""
    if not item.get("question_id") or schema_version(db) < 33:
        return True
    row = followups.get(db, store, item["question_id"])
    if not row or not row["finding_id"]:
        return True
    if row["state"] == "revoked":
        return False
    if not inquiry.opted(row):
        return True
    approval = item["original_channel"] == "research_execution"
    if approval and not item["pending"]:
        # Already accepted work still needs its own redacted status and accounting.
        return True
    if (
        row["state"] != "active"
        or row["dirty"]
        or (item.get("deadline") and item["deadline"] <= now)
    ):
        return False
    try:
        h = followups.authority(store, row, now=now)
        followups._verify(db, store, row, h, now)
        if approval:
            from .question_execution import for_question

            offer = for_question(db, store, row["question_id"]).get(
                "question_offer", {}
            )
            return (
                offer.get("offer_id") == item["action_id"]
                and not offer.get("unavailable")
                and offer.get("state") == "pending"
            )
        if row["decision_id"] != item["decision_id"]:
            return False
        if item["original_channel"] == "research_analysis":
            from .analysis_methods import reading

            run = inquiry.current(db, store, row)
            value = reading(db, store, row, h, run, now)
            if value and brief:
                item["summary"] = value["summary"]
            return bool(value)
        if item["original_channel"] == "research_literature":
            from .paper_queries import details

            run = inquiry.current(db, store, row)
            info = details(db, store, h, run, now).get("investigation", {}) if run else {}
            if info.get("state") != "sealed" or not info.get("independent"):
                return False
            if brief:
                item["summary"] = info["summary"]
            return True
        if brief:
            result = current(db, store, row, json.loads(row["result"]), False).get(
                "inquiry"
            )
            if result:
                item["title"] = result["change"]
                item["summary"] = result["basis"] + result["next"]
        return True
    except followups.UNAVAILABLE:
        return False
