"""A bounded choice over verified references. No services, tools, grants or writes."""

from __future__ import annotations

from dataclasses import asdict, dataclass

from . import check_experience
from .check_selection import select_check
from .decision_models import CheckPlan

METHOD = "inquiry/1"
MAX_TURNS = 3
NO_GAIN = 2


@dataclass(frozen=True)
class Direction:
    key: str
    refs: tuple[str, ...]
    check: str
    outcomes: tuple[tuple[str, str], ...]
    stop: str
    counter: bool = False
    existing: bool = False
    rare: bool = False
    local: bool = True
    cost: int | None = 0
    wait: int = 0
    available: bool = True

    def separates(self):
        return (
            self.available
            and self.refs
            and self.stop
            and self.check
            and type(self.cost) is int
            and self.cost >= 0
            and self.wait >= 0
            and len(dict(self.outcomes)) == len(self.outcomes)
            and len({v for _, v in self.outcomes}) > 1
            and all(k and v for k, v in self.outcomes)
        )

    def record(self):
        return asdict(self)


def choose(pool, *, used=(), rejected=(), budget=0, turn=0, idle=0, attempts=0):
    """The shadow choice is diagnostic only. It cannot initiate a second request."""
    if turn >= MAX_TURNS or idle >= NO_GAIN:
        return None, "exhausted"
    if len(pool) > 3 or len({d.key for d in pool}) != len(pool):
        raise ValueError("每轮最多三个不同方向")
    eligible = [
        d
        for d in pool
        if d.key not in used
        and d.key not in rejected
        and d.separates()
        and d.cost <= budget
    ]
    if not eligible:
        return None, "waiting"

    def rank(d):
        return (
            0 if d.counter else 1 if d.existing else 2 if d.rare else 3,
            not d.local,
            d.cost,
            d.wait,
            d.key,
        )

    def old(d):
        return (not d.local, not d.rare if (attempts + 1) % 4 == 0 else False)

    return min(eligible, key=rank), min(eligible, key=old).key


def grouped_plan():
    """Predictions about observable patterns, never a claim of exclusive causes."""
    return CheckPlan.model_validate(
        {
            "worlds": [
                {"id": "mix", "action": "sampling", "forecast": "stable"},
                {"id": "within", "action": "version", "forecast": "residual"},
                {"id": "offset", "action": "inspect", "forecast": "offset"},
            ],
            "choices": [
                {
                    "key": "groups",
                    "available": True,
                    "cost": 0,
                    "predictions": {
                        "mix": "stable",
                        "within": "residual",
                        "offset": "offset",
                    },
                }
            ],
            "budget": 0,
        }
    )


PATTERNS = {"within_group": "residual", "mix": "stable", "offset": "offset"}


def compare_reading(design, reason):
    """Interpret the forecast that was actually locked. Never fit a new plan to a reading."""
    if reason not in PATTERNS or not design:
        return {}
    selected = design["selection"]
    response = check_experience.conditional_observation(
        design,
        (),
        selected["check"],
        PATTERNS[reason],
    )
    if response.reason != "sufficient" or selected["check"] != "groups":
        return {}
    return {
        "value": PATTERNS[reason],
        "action": response.action,
        "remaining": list(response.remaining),
        "excluded": sorted(set(selected["remaining"]) - set(response.remaining)),
    }


GROUPS = (
    ("各组正确率不变", "先核对样本构成，暂缓重训"),
    ("对齐构成后仍有差异", "先核对标签版本和组内表现"),
    ("组内变化抵消", "逐组检查，保留两种解释"),
)
VERSIONS = (
    ("标签或样本定义不同", "暂停比较，核对口径"),
    ("定义相同", "继续核对分组结果"),
)
OPPOSING = (
    ("反例适用", "保留冲突，暂停采用原判断"),
    ("条件不同", "分开比较两组记录"),
)


def candidates(grouped, sources, conflict=False, forecast=None, *, incompatible=False):
    refs = tuple(src.ident for src in sources)
    opposing = tuple(src.ident for src in sources if src.critical)
    pool = []
    if grouped and select_check(grouped_plan()).reason == "discriminating":
        pool.append(
            Direction(
                "groups",
                refs,
                "查两批已存的分组正确数和分母",
                GROUPS,
                "已有足够读数或同批原件已查完即停止",
                existing=True,
            )
        )
    if conflict or opposing:
        pool.append(
            Direction(
                "counter",
                refs,
                "核实反例的样本、口径和适用范围",
                OPPOSING,
                "冲突无法排除时不做归因",
                counter=True,
            )
        )
    if grouped:
        pool.append(
            Direction(
                "versions",
                refs,
                "查同一对象的版本和对照条件",
                VERSIONS,
                "定义无法对齐就暂缓判断",
                rare=True,
                counter=incompatible,
            )
        )
    elif forecast:
        alternatives = forecast.get("alternatives") or []
        if len(alternatives) == 2 and all(
            a.get("prediction") and a.get("explanation") for a in alternatives
        ):
            outcomes = tuple(
                (a["prediction"], "回看“" + a["explanation"] + "”的适用条件")
                for a in alternatives
            )
            pool.append(
                Direction(
                    "original",
                    refs,
                    "核对已有原件中是否出现预期差异",
                    outcomes,
                    forecast.get("stop_when") or "没有可比读数就等候",
                    existing=True,
                )
            )
        pool.append(
            Direction(
                "versions",
                refs,
                "核对同一对象的记录条件",
                (("口径不符", "分开记录"), ("条件可比", "对照原预测")),
                "缺少可比条件就暂缓判断",
                rare=True,
                counter=incompatible,
            )
        )
    if not pool and refs:
        pool.append(
            Direction(
                "scope",
                refs,
                "对照原件中的适用条件与反面证据",
                OPPOSING,
                "没有可核对的独立记录就等待",
                rare=True,
            )
        )
    if refs and len(pool) < 3:
        from . import followups, paper_evidence

        gap = paper_evidence.topic(sources) if followups.enabled(21) else ""
        if gap:
            pool.append(Direction(
                "literature", refs, paper_evidence.TOPICS[gap][0],
                (("适用", "核对本地对照条件"), ("反例", "先检查适用范围")),
                "已有原文足够或权限不足时停止外查", local=False,
            ))
    return pool


def relations(nodes, edges):
    """Only derivation has a direction of ancestry. Other links may coexist."""
    parents = {name: set() for name in nodes}
    checked = []
    for a, kind, b in edges:
        if (
            a not in parents
            or b not in parents
            or a == b
            or kind
            not in {"derived", "competes", "complements", "equivalent", "corrected"}
        ):
            raise ValueError("解释关系无效")
        if kind == "derived":
            parents[b].add(a)
        checked.append({"from": a, "kind": kind, "to": b})
    while parents:
        roots = {k for k, v in parents.items() if not v}
        if not roots:
            raise ValueError("不能把派生解释连回祖先")
        parents = {k: v - roots for k, v in parents.items() if k not in roots}
    return checked


def lock(forecast, grouped, pool, selected, shadow, snapshot=""):
    alternatives = forecast.get("alternatives") or []
    branches = [
        {"id": str(i), "explanation": a["explanation"], "prediction": a["prediction"]}
        for i, a in enumerate(alternatives[:2], 1)
    ]
    links = []
    if len(branches) == 2:
        links.append(("1", "competes", "2"))
        if grouped:
            links.append(("1", "complements", "2"))
            branches.append(
                {
                    "id": "3",
                    "explanation": "评测口径改变",
                    "prediction": "同组标签或样本定义不一致",
                }
            )
            links.append(("2", "derived", "3"))
    return {
        "objective": forecast.get("decision_at_stake", ""),
        "branches": branches,
        "relations": relations([b["id"] for b in branches], links),
        "directions": [item.record() for item in pool],
        "selected": selected.key if selected else "",
        "shadow": shadow,
        "forecast": forecast.get("stop_when", ""),
        **(
            {"design": check_experience.conditional_design(grouped_plan(), snapshot)}
            if grouped
            else {}
        ),
    }
