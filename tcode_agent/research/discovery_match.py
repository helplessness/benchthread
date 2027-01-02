"""Conservative, bounded combinations. No model prompts, remote calls or automatic knowledge writes."""

from __future__ import annotations

import re
from collections import Counter, defaultdict, deque

from .decision_store import digest
from .read_service import _terms

RULE = "contrast/2"
_POS = re.compile(
    r"\b(?:rise[sn]?|rose|grow[sn]?|grew|higher|increas(?:e[ds]?|ing)|up)\b|提高|增大|上升|升高|增加|增多|增长",
    re.I,
)
_NEG = re.compile(
    r"\b(?:fall[sen]*|fell|lower|declin(?:e[ds]?|ing)|decreas(?:e[ds]?|ing)|down)\b|降低|变小|下降|减小|减少|下滑",
    re.I,
)
_UNCLEAR = re.compile(
    r"\b(?:no|not|never|neither|cannot|lack(?:s|ed|ing)?|without|unlikely|unclear|unknown|might|may|could|"
    r"possibly|whether|hypothesi[sz]e[ds]?|expected|would|potentially|if)\b|n['’]t\b|"
    r"未|不|无|没有|可能|假设|预期|预计|尚待|尚难|如果|能否|是否|[?？]",
    re.I,
)
_CONTROL = re.compile(
    r"\b(?:controls?|baseline|placebo|holdout|randomized|paired|ablation)\b|对照|基线|随机|留出|配对|消融", re.I
)
_NON_SUBJECT = {
    "the",
    "and",
    "for",
    "with",
    "from",
    "which",
    "this",
    "when",
    "are",
    "can",
    "how",
    "does",
    "data",
    "control",
    "analysis",
    "study",
    "是否",
    "可能",
    "结果",
    "问题",
    "提高",
    "下降",
    "上升",
    "增加",
    "变化",
    "影响",
    "数据",
    "分析",
    "对照",
}


def _norm(value):
    return " ".join(str(value or "").casefold().split())


def _direction(value):
    if not value or _UNCLEAR.search(str(value)):
        return 0
    return int(bool(_POS.search(str(value)))) - int(bool(_NEG.search(str(value))))


def _source_direction(source):
    if source.get("type") == "measurement":
        return source.get("direction", 0) if source.get("baseline") else 0
    return _direction(source.get("value")) if source.get("type") == "fact" else 0


def _check(old, new, subject):
    if old["origin"] == new["origin"] or old["signature"] == new["signature"]:
        return "", "copy"
    if new["domain"] == "project":
        if not old["metric"] or _norm(old["metric"]) != _norm(new["metric"]) or old["type"] != new["type"]:
            return "", "unrelated"
        for key in ("unit", "method", "condition", "scope", "label"):
            if old.get(key, "") != new.get(key, ""):
                return "", key
        if old["type"] == "measurement":
            if not old.get("baseline") or old.get("baseline") != new.get("baseline"):
                return "", "baseline"
            if old["baseline_id"] != new["baseline_id"]:
                return "", "different_control"
            if _source_direction(old) * _source_direction(new) == -1:
                return "measured", ""
            return "", "no_difference"
        if old["type"] == "paired_count":
            if old["label"] and old["scope"] and old["value"] != new["value"]:
                return "recount", ""
        elif old["type"] == "fact":
            same_subject = (
                (old.get("question") and old["question"] == new.get("question"))
                or (old.get("experiment") and old["experiment"] == new.get("experiment"))
                or (old.get("label") and old.get("scope"))
            )
            if not same_subject:
                return "", "unverified_subject"
            if _source_direction(old) * _source_direction(new) == -1:
                return "contrast", ""
        return "", "no_difference"
    # A shared keyword or a negative result on its own is never a contradiction.
    field = _norm(old["metric"])
    remaining = subject - _terms(field)
    if not _source_direction(old) or not remaining or len(field) < 2:
        return "", "no_controlled_counterexample"
    for sentence in re.split(r"(?<=[。！？])|[\n;；]|(?<=[.!?])\s", new["text"]):
        if not field or field not in _norm(sentence) or not _CONTROL.search(sentence):
            continue
        if field.isascii() and not re.search(
            r"(?<![a-z0-9])" + re.escape(field) + r"(?![a-z0-9])", _norm(sentence)
        ):
            continue
        if not (remaining & _terms(sentence)):
            continue
        where = _norm(sentence).index(field)
        nearby = _norm(sentence)[max(0, where - 40) : where + len(field) + 60]
        if _direction(nearby) == _direction(sentence) and _source_direction(old) * _direction(sentence) == -1:
            return "analogy", ""
    return "", "no_controlled_counterexample"


def _ref(source):
    return {
        k: source[k]
        for k in (
            "domain",
            "key",
            "source",
            "version",
            "locator",
            "signature",
            "metric",
            "unit",
            "method",
            "condition",
            "label",
            "scope",
            "baseline_id",
        )
        if source.get(k)
    }


def _proposal(kind, a, b):
    field = a["metric"][:100]
    if kind == "measured":
        title = f"{field} 相对同一基线的变化为什么相反？"
        change = f"两批相对基线的均值差分别为 {a['delta']:+.6g} 和 {b['delta']:+.6g} {a['unit']}。"
        impact = "相同条件和测量方法下出现反向变化，尚不能据此认定差异显著。"
        test, stop = "先检查批次、样本独立性与波动范围。", "若波动可解释差异，先保留记录，暂不增加实验。"
    elif kind == "recount":
        title = "同一批样本的配对计数为何不同？"
        change = f"相同标签版本下，记录分别为 {a['value']} 和 {b['value']}。"
        impact = "计数差异可能改变原先的筛选决定。"
        test, stop = "先对齐样本编号与去重规则。", "对齐后计数一致就停止，仍不同则核对差异样本。"
    elif kind == "contrast":
        title = f"为什么 {field} 的变化方向相反？"
        change = f"原记录为“{str(a['value'])[:80]}”，新记录为“{str(b['value'])[:80]}”。"
        impact = "若样本和测量口径一致，原判断的适用范围需复核。"
        test, stop = "先对齐样本、基线与测量口径。", "口径不同就分开记录，口径一致再找独立对照。"
    else:
        title = f"另一项研究对 {field} 的对照能否区分当前解释？"
        change = "另一来源提到了方向相反的结果及对照。尚未核实对象是否可比。"
        impact = "若对照可迁移，可区分真实变化和基线差异。"
        test, stop = (
            "先读原文，核对对象、单位和控制条件，再比较两种解释的预测。",
            "对象或条件无法对应，或两种预测相同，就放弃这个类比。",
        )
    return dict(
        kind=kind,
        title=title,
        change=change,
        impact=impact,
        check=test,
        stop=stop,
        sources=[_ref(a), _ref(b)],
        rule=RULE,
        signature=digest([kind, sorted([a["signature"], b["signature"]])]),
    )


def combine(text, anchors, incoming, *, known=(), prior=(), turn=0, limit=3):
    """Index by variable. Sample rare strata first and rotate tails instead of an all-pairs comparison."""
    subject = _terms(text) - _NON_SUBJECT
    groups = defaultdict(list)
    for a in anchors:
        if a.get("metric"):
            groups[_norm(a["metric"])].append(a)
    order = sorted(groups, key=lambda name: (len(groups[name]), name))

    def rotate(items):
        if not items:
            return []
        n = turn % len(items)
        return items[n:] + items[:n]

    buckets = {}
    for field in order:
        values = groups[field]
        buckets[field] = [values[0], *rotate(values[1:])[:3]]
    compact = [buckets[field][0] for field in rotate(order)[:16]]
    sources = defaultdict(deque)
    for row in incoming:
        sources[row["domain"]].append(row)
    order = sorted(sources, key=lambda key: (len(sources[key]), key))
    for group in sources.values():
        if group:
            group.rotate(-(turn * 31 % len(group)))
    ranked, excluded, checked = {}, Counter(), 0
    seen, proposed = set(known), set(prior)
    while order and checked < 4000:
        for key in tuple(order):
            if checked >= 4000:
                break
            row = sources[key].popleft()
            if not sources[key]:
                order.remove(key)
            checked += 1
            if row["signature"] in seen:
                excluded["copy"] += 1
                continue
            seen.add(row["signature"])
            matches = buckets.get(_norm(row.get("metric")), []) if key == "project" else compact
            failure = "unrelated"
            for a in matches:
                kind, failure = _check(a, row, subject)
                if not kind:
                    continue
                item = _proposal(kind, a, row)
                if item["signature"] not in proposed:
                    ranked[item["signature"]] = item
                else:
                    excluded["already_reviewed"] += 1
                break
            else:
                excluded[failure] += 1
    # Keep rare sources represented even when there are many equally ranked hits.
    proposals, lanes = [], defaultdict(deque)
    for item in sorted(ranked.values(), key=lambda x: x["signature"]):
        first, second = item["sources"]
        lanes[second["domain"], first["metric"]].append(item)
    order = sorted(lanes, key=lambda k: (len(lanes[k]), k))
    while order:
        for lane in tuple(order):
            proposals.append(lanes[lane].popleft())
            if not lanes[lane]:
                order.remove(lane)
        if len(proposals) >= limit:
            break
    return proposals[:limit], dict(
        scanned=checked,
        excluded=dict(excluded),
        pending=max(0, len(ranked) - limit) + sum(map(len, sources.values())),
    )


def recurring_issue(tracked, records):
    """Find a shared comparison problem across two explicitly followed discrepancies.

    Each field must already have a counter-observation. Shared sample IDs
    define a comparison, never a claim of independent replication.
    """
    groups = defaultdict(dict)
    for item in tracked:
        if item["kind"] not in {"contrast", "measured"} or len(item["sources"]) != 2:
            continue
        a, b = item["sources"]
        if a["domain"] != "project" or b["domain"] != "project":
            continue
        old, new = records.get(a["key"]), records.get(b["key"])
        if not old or not new or _check(old, new, set())[0] != item["kind"]:
            continue
        field = _norm(old["metric"])
        if not field:
            continue
        if item["kind"] == "contrast":
            context = (old.get("label"), old.get("scope"))
        else:
            context = (old.get("method"), old.get("condition"))
        if not all(context):
            continue
        match = (item["kind"], context)
        groups[match].setdefault(field, (item, old, new))

    for (kind, context), fields in groups.items():
        if len(fields) < 2:
            continue
        (left, a, b), (right, c, d) = list(fields.values())[:2]
        if len({m["origin"] for m in (a, b, c, d)}) != 4:
            continue
        first, second = a["metric"][:60], c["metric"][:60]
        common = "样本和标签版本" if kind == "contrast" else "测量方法和条件"
        return dict(
            kind="alignment",
            title=f"{first} 与 {second} 的分歧是否来自同一处口径差异？",
            change=f"两个已跟踪的问题使用相同的{common}，各有两条方向相反的记录。",
            impact="如果两处差异都随同一项校正消失，应先复查共同的数据处理步骤。不能视作两次独立验证。",
            check="先用已有记录对齐分组和方向定义，分别复算两个指标。",
            stop="若样本无法对应，或统一口径后仅一项改变，分开跟踪。",
            sources=[_ref(m) for m in (a, b, c, d)],
            parents=[left["tracked"], right["tracked"]],
            rule="alignment/1",
            signature=digest(
                [
                    "alignment",
                    kind,
                    context,
                    sorted([_norm(first), _norm(second)]),
                    sorted([left["signature"], right["signature"]]),
                ]
            ),
        )
    return None
