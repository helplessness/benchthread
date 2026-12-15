"""The complete editable surface for native harness improvement.

Both replay and native turns call decide(). Policies select host-defined
transformations. They cannot supply instructions, tools, executables or scores.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass, replace
from typing import Any

from .observations import digest, unchanged_repeat

SCHEMA = 1
# One conservative edit and one more selective alternative per component.
EDITS = {
    "tools": ("recover", "avoid_repeat"),
    "memory": ("same_task", "distinct_paths"),
    "skill": ("explicit", "experienced"),
    "source": ("passage", "targeted"),
}
FAMILIES = {"general": ("tools", "memory"), "domain": ("skill", "source")}
DESCRIPTIONS = {
    "native": "沿用当前行为",
    "recover": "失败后先核对原因和已完成步骤，避免原样重试",
    "avoid_repeat": "识别重复调用或停滞，优先复查已有结果",
    "same_task": "只参考同类任务中已验收的经验",
    "distinct_paths": "筛选同类经验，合并相同的执行路径",
    "explicit": "同分附近的候选优先展示精确匹配的 Skill",
    "experienced": "关键词相近时参考同一环境中多次验收的 Skill",
    "passage": "优先检查已读正文，区分摘要、题录和正文",
    "targeted": "先匹配指定来源，再检查证据层级和原文",
}
# Procedure fragments are part of the reviewed host, never learned text.
PROCEDURES = {
    "diagnose": "先定位上次失败的原因。复用已成功的结果，只在前提发生变化时再考虑原步骤。",
    "replan": "先比较已得到的结果与尚未满足的条件。停止无新信息的重复调用，改用现有证据或说明缺口。",
    "pending": "先核对已有回执，等待尚未完成的步骤。不要重复提交或把受理当成成功。",
    "verify": "将关键结论逐条与同一来源的原文核对，检查否定、条件、单位和对象。相反结论不能共用同一依据。",
    "qualify": "明确区分已读的题录、摘要、目录和正文。缺少支持决定性结论的段落时，缩小断言或标明待核实。",
    "named_gap": "指定来源尚未全部匹配到读取回执。逐项说明哪些仍待核对，不要用其他材料替代指定来源。",
    "wiki_read": "Wiki 的定位信息和页面摘要只能帮助定位。需回答页面内容时，在授权范围内核对最新版本的逐条结论和来源。",
    "wiki_limits": "逐条区分 Wiki 中有依据、已过期、冲突和待核实的结论。保留警告和证据缺口，用户笔记不能作为论文证据。",
    "wiki_check": "按当前 Wiki 版本逐条核对结论与原始证据锚点，检查对象、条件和方向。页面的来源清单不能代替逐条依据。",
}

WIKI_CHECKS = {"locator": "wiki_read", "uncertain": "wiki_limits", "anchored": "wiki_check"}


@dataclass(frozen=True)
class Policy:
    tools: str = "native"
    memory: str = "native"
    skill: str = "native"
    source: str = "native"

    def __post_init__(self):
        for key, allowed in EDITS.items():
            if getattr(self, key) not in ("native", *allowed):
                raise ValueError(f"未知的策略选项 {key}")

    def edit(self, key: str, value: str) -> Policy:
        return replace(self, **{key: value})

    def changes(self, base: Policy) -> dict[str, str]:
        return {key: getattr(self, key) for key in EDITS if getattr(self, key) != getattr(base, key)}

    @property
    def fingerprint(self) -> str:
        return digest([SCHEMA, asdict(self), PROCEDURES])[:16]


@dataclass(frozen=True)
class Example:
    key: str
    task: str
    path: tuple[str, ...]
    skills: tuple[str, ...] = ()
    compatible: bool = False


@dataclass(frozen=True)
class Source:
    key: str
    level: str
    target: bool = False


@dataclass(frozen=True)
class Inputs:
    task: str
    query: str = ""
    skills: tuple[dict[str, Any], ...] = ()
    examples: tuple[Example, ...] = ()
    memory_limit: int = 2
    sources: tuple[Source, ...] = ()
    events: tuple[dict[str, Any], ...] = ()
    stalled: bool = False
    needs_evidence: bool = False
    wiki: str = ""
    missing_source: bool = False
    checkpoint_only: bool = False


@dataclass(frozen=True)
class Decision:
    # The first skill is a recommendation, never permission to load it.
    skill: str
    tools: str
    memory: tuple[str, ...]
    source: str
    evidence: str

    def instructions(self) -> list[str]:
        return [PROCEDURES[key] for key in (self.tools, self.evidence) if key in PROCEDURES]


def choose_skill(policy: Policy, data: Inputs) -> str:
    if not data.skills:
        return ""
    top = data.skills[0]
    first = str(top.get("name", ""))
    # A pinned/selected or auto-loadable candidate belongs to the host router.
    # Rerank only suggestions it has already admitted for disambiguation.
    if (policy.skill == "native" or any(row.get("route_decision") != "clarify"
            or row.get("selected") or row.get("auto_load_eligible") for row in data.skills)):
        return first
    mentions = Counter(skill for ex in data.examples if ex.compatible and ex.task == data.task
                       for skill in set(ex.skills))
    query = data.query.casefold()

    def fit(row):
        # Vector search is optional. A missing vector does not invalidate an
        # exact hit from the router's independent lexical matcher.
        if (row.get("negative_hits") or row.get("negative_score")
                or (row.get("scoring_complete") is False
                    and (row.get("component_states") or {}).get("rule") != "available")):
            return (-1, 0)
        if ("score" in row and "score" in top and "route_margin" in top
                and round(top["score"] - row["score"], 6) > top["route_margin"]):
            return (-1, 0)
        triggers = row.get("rule_hits", [row.get("name"), *(row.get("trigger_keywords") or [])])
        specificity = max((len(term) for term in triggers if isinstance(term, str)
                           and len(term) >= 2 and term.casefold() in query), default=0)
        return (specificity, int(policy.skill == "experienced" and mentions[row["name"]] >= 2))

    winner = max(data.skills, key=fit)
    return str(winner["name"]) if fit(winner)[0] > 0 else first


def choose_memory(policy: Policy, data: Inputs) -> tuple[str, ...]:
    keys, paths = [], set()
    for item in data.examples:
        if len(keys) >= data.memory_limit:
            break
        if policy.memory != "native" and item.task != data.task:
            continue
        if policy.memory == "distinct_paths" and item.path in paths:
            continue
        keys.append(item.key)
        paths.add(item.path)
    return tuple(keys)


def recovery(policy: Policy, data: Inputs) -> str:
    if policy.tools == "native":
        return ""
    if any(event["state"] == "deferred" for event in data.events):
        return "pending"
    if data.stalled and data.checkpoint_only and policy.tools == "recover":
        return "diagnose"
    if data.stalled or (policy.tools == "avoid_repeat" and unchanged_repeat(data.events)):
        return "replan"
    last = {event["tool"]: event["state"] for event in data.events
            if event["state"] in ("completed", "error")}
    return "diagnose" if "error" in last.values() else ""


def choose_source(policy: Policy, data: Inputs) -> tuple[str, str]:
    if not data.needs_evidence:
        return "", ""
    if data.wiki in WIKI_CHECKS:
        return "", (WIKI_CHECKS[data.wiki] if policy.source != "native" else "")
    if policy.source == "native":
        return (data.sources[0].key if data.sources else ""), ""
    if data.missing_source:
        return "", "named_gap"
    candidates = data.sources
    if any(row.target for row in candidates):
        if policy.source == "passage" and not all(row.target for row in candidates):
            return "", "qualify"
        candidates = tuple(row for row in candidates if row.target)
    rank = {"body": 4, "excerpt": 3, "abstract": 2, "index": 1, "metadata": 0}
    best = max(candidates, key=lambda row: rank.get(row.level, -1), default=None)
    return (best.key if best else ""), ("verify" if best and best.level in {"body", "excerpt"} else "qualify")


def decide(policy: Policy, data: Inputs) -> Decision:
    source, evidence = choose_source(policy, data)
    return Decision(choose_skill(policy, data), recovery(policy, data),
                    choose_memory(policy, data), source, evidence)
