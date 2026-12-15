"""Labelled, in-memory decision replays. Only the grader receives labels."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path

from .observations import digest
from .policy import EDITS, Decision, Example, Inputs, Source


@dataclass(frozen=True)
class Case:
    key: str
    split: str
    component: str
    inputs: Inputs
    expected: str | tuple[str, ...]

    def passed(self, choice: Decision) -> bool:
        if self.component == "source":
            return (choice.source, choice.evidence) == self.expected
        return getattr(choice, self.component) == self.expected


def _skill(name, trigger, **extra):
    return dict(name=name, trigger_keywords=[trigger], route_decision="clarify", **extra)


def _event(tool, state="completed", repeat=False):
    return {"tool": tool, "state": state, "repeat": repeat}


def _history(task, name):
    return tuple(Example(str(i), task, ("skill", "read"), (name,), True) for i in range(2))


def benchmark() -> list[Case]:
    """Small fixed contracts for the selectors, not a task-quality leaderboard."""
    return [
        Case("explicit-format", "train", "skill", Inputs("file", "核对 CSV 表格", (
            _skill("tables", "表格"), _skill("csv-check", "CSV 表格"))), "csv-check"),
        Case("catalog-history", "train", "skill", Inputs("audit", "检查引用", (
            _skill("links", "引用"), _skill("references", "引用")), _history("audit", "references")), "references"),
        Case("negative-trigger", "train", "skill", Inputs("code", "生成更新日志", (
            _skill("release", "日志"), _skill("audit", "更新日志", negative_hits=["生成"]))), "release"),
        Case("preserve-loaded", "train", "skill", Inputs("web", "截图到本地", (
            _skill("browser", "截图", selected=True), _skill("capture", "截图到本地"))), "browser"),
        Case("named-export", "holdout", "skill", Inputs("design", "export svg", (
            _skill("graphics", "export"), _skill("vector", "export SVG"))), "vector"),
        Case("verified-history", "holdout", "skill", Inputs("writing", "校对术语", (
            _skill("copy", "术语"), _skill("glossary", "术语")), _history("writing", "glossary")), "glossary"),
        Case("new-task", "holdout", "skill", Inputs("planning", "整理表格", (
            _skill("sheets", "表格"), _skill("review", "表格")), _history("finance", "review")), "sheets"),
        Case("no-eligible-skill", "holdout", "skill", Inputs("unrouted", "hello"), ""),
        Case("failed-lookup", "train", "tools", Inputs("code", events=(
            _event("glob", "error"), _event("read"))), "diagnose"),
        Case("identical-read", "train", "tools", Inputs("wiki", events=(
            _event("read"), _event("read", repeat=True))), "replan"),
        Case("checkpoint-only", "train", "tools", Inputs("report", stalled=True), "replan"),
        Case("different-arguments", "train", "tools", Inputs("report", events=(
            _event("read"), _event("read"))), ""),
        Case("lost-route", "holdout", "tools", Inputs("web", events=(_event("webfetch", "error"),)), "diagnose"),
        Case("unchanged-lookup", "holdout", "tools", Inputs("file", events=(
            _event("glob"), _event("glob", repeat=True))), "replan"),
        Case("already-queued", "holdout", "tools", Inputs("jobs", stalled=True, events=(
            _event("submit", "deferred"),)), "pending"),
        Case("fixed-in-turn", "holdout", "tools", Inputs("code", events=(
            _event("read", "error"), _event("read"))), ""),
        Case("prefer-read-passage", "train", "source", Inputs("paper", needs_evidence=True, sources=(
            Source("toc", "index"), Source("result", "body"))), ("result", "verify")),
        Case("named-abstract", "train", "source", Inputs("wiki", needs_evidence=True, sources=(
            Source("other", "body"), Source("requested", "abstract", True))), ("requested", "qualify")),
        Case("unread", "train", "source", Inputs("paper", needs_evidence=True), ("", "qualify")),
        Case("ordinary-response", "train", "source", Inputs("general", sources=(
            Source("old", "abstract"),)), ("", "")),
        Case("wiki-summary-only", "train", "source", Inputs("wiki", needs_evidence=True, wiki="locator"),
             ("", "wiki_read")),
        Case("missing-requested-source", "train", "source", Inputs("paper", needs_evidence=True,
             missing_source=True, sources=(Source("another", "body"),)), ("", "named_gap")),
        Case("wiki-source-warning", "holdout", "source", Inputs("wiki", needs_evidence=True, wiki="uncertain"),
             ("", "wiki_limits")),
        Case("wiki-with-anchors", "holdout", "source", Inputs("wiki", needs_evidence=True, wiki="anchored"),
             ("", "wiki_check")),
        Case("weak-reference", "holdout", "source", Inputs("review", needs_evidence=True, sources=(
            Source("listing", "metadata"), Source("intro", "abstract"))), ("intro", "qualify")),
        Case("different-article", "holdout", "source", Inputs("paper", needs_evidence=True, sources=(
            Source("unrelated", "excerpt"), Source("target", "body", True))), ("target", "verify")),
        Case("target-index", "holdout", "source", Inputs("web", needs_evidence=True, sources=(
            Source("unrelated", "body"), Source("toc", "index", True))), ("toc", "qualify")),
        Case("no-source-needed", "holdout", "source", Inputs("chat"), ("", "")),
        Case("wrong-topic", "train", "memory", Inputs("paper", examples=(
            Example("a", "code", ("read",)), Example("b", "paper", ("webfetch",)))), ("b",)),
        Case("redundant", "train", "memory", Inputs("code", examples=(
            Example("a", "code", ("read",)), Example("b", "code", ("read",)),
            Example("c", "code", ("glob", "read")))), ("a", "c")),
        Case("valid-order", "train", "memory", Inputs("help", examples=(
            Example("a", "help", ("glob",)), Example("b", "help", ("read",)))), ("a", "b")),
        Case("cross-topic", "holdout", "memory", Inputs("wiki", examples=(
            Example("u", "report", ("read",)),)), ()),
        Case("same-work", "holdout", "memory", Inputs("file", examples=(
            Example("x", "file", ("glob",)), Example("y", "file", ("glob",)))), ("x",)),
        Case("bounded", "holdout", "memory", Inputs("review", memory_limit=1, examples=(
            Example("p", "review", ("skill",)), Example("q", "review", ("webfetch",)))), ("p",)),
    ]


def load_cases(path: Path) -> list[Case]:
    """Local CLI only. No commands, workspace writes or provider access."""
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        item = json.loads(line)
        raw = dict(item.pop("inputs"))
        raw["events"] = tuple(raw.get("events", ()))
        raw["skills"] = tuple(raw.get("skills", ()))
        raw["examples"] = tuple(Example(**{**row, "path": tuple(row["path"]),
                                           "skills": tuple(row.get("skills", ()))})
                                for row in raw.get("examples", ()))
        raw["sources"] = tuple(Source(**row) for row in raw.get("sources", ()))
        if isinstance(item["expected"], list):
            item["expected"] = tuple(item["expected"])
        rows.append(Case(inputs=Inputs(**raw), **item))
    validate(rows)
    return rows


def validate(cases: list[Case]) -> str:
    if not cases or len({case.key for case in cases}) != len(cases):
        raise ValueError("样例为空或标识重复")
    seen = set()
    for case in cases:
        if (not isinstance(case.key, str) or not case.key.strip()
                or case.split not in ("train", "holdout") or case.component not in EDITS):
            raise ValueError("样例分组或目标无效")
        data = case.inputs
        if (not isinstance(data.task, str) or not data.task or not isinstance(data.query, str)
                or type(data.memory_limit) is not int or not 0 <= data.memory_limit <= 100
                or len({row.key for row in data.sources}) != len(data.sources)
                or len({row.key for row in data.examples}) != len(data.examples)
                or any(not row.get("name") for row in data.skills)
                or any(not row.get("tool") or row.get("state") not in {"completed", "error", "skipped", "deferred"}
                       for row in data.events)):
            raise ValueError(f"样例输入无效 {case.key}")
        if (case.component in {"tools", "skill"} and not isinstance(case.expected, str)
                or case.component in {"memory", "source"} and not isinstance(case.expected, tuple)
                or case.component == "source" and len(case.expected) != 2):
            raise ValueError(f"样例标签形状无效 {case.key}")
        key = digest(asdict(case.inputs))
        if key in seen:
            raise ValueError("样例输入重复，不能重复计数或同时用于拟合和验收")
        seen.add(key)
    if not all(any(row.split == split for row in cases) for split in ("train", "holdout")):
        raise ValueError("需要互相独立的开发样例和留出样例")
    return digest([asdict(case) for case in cases])
