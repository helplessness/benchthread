"""Typed, inert ResearchPack appendix. Never copy chat, raw rows, location paths or full text."""

from __future__ import annotations

import json
import re
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from . import analysis_methods as methods
from .decision_store import digest
from .models import canonical_json
from .pack import ResearchPackRedactor

FORMAT = "study-appendix/1"
Hash = Annotated[str, Field(pattern=r"^(sha256:)?[0-9a-f]{64}$")]
Count = Annotated[int, Field(ge=0, le=10**12)]
Pair = Annotated[list[Count], Field(min_length=2, max_length=2)]
_REDACT = re.compile(
    r"(?i)(?:[a-z]{2,12}://|www\.|(?:^|[\s，。(（=])(?:/|[a-z]:\\|~[/\\]|\.\.?[/\\])|"
    r"\\|@|(?:secret|token|password|authorization|bearer|cookie|api[_-]?key|密钥|口令|密码)\s*[:：= ]|"
    r"<[^>]+>|\]\(|!\[|[\x00-\x1f\u202a-\u202e\u2066-\u2069])"
)


def public(value):
    value = " ".join(str(value or "").split())
    safe = ResearchPackRedactor(max_string_chars=1000).text(value)
    if safe != value or _REDACT.search(value):
        return "已省略敏感内容"
    return safe


def _safe(value):
    if public(value) != value:
        raise ValueError("报告含敏感位置或未经处理的文字")
    return value


Short = Annotated[str, Field(max_length=1200), AfterValidator(_safe)]


class Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Row(Frozen):
    group: Short
    before: Pair
    after: Pair
    weight: Pair | None = None
    cells: Annotated[list[Count], Field(min_length=4, max_length=4)] | None = None
    points: float | None = None
    interval: Annotated[list[float], Field(min_length=2, max_length=2)] | None = None

    @model_validator(mode="after")
    def _known(self):
        for pair in (self.before, self.after, self.weight):
            if pair and (not pair[1] or pair[0] > pair[1]):
                raise ValueError("分母或分子不符")
        if self.cells:
            from .analysis_receipts import _pair

            row = _pair(
                {
                    "both": self.cells[0],
                    "old_only": self.cells[1],
                    "new_only": self.cells[2],
                    "neither": self.cells[3],
                    "matched": sum(self.cells),
                }
            )
            if (
                self.weight is not None
                or self.before != row["before"]
                or self.after != row["after"]
                or self.points != row["points"]
                or self.interval != row["interval"]
            ):
                raise ValueError("配对表、分母或区间不符")
        elif self.interval is not None or self.points is not None:
            raise ValueError("本表没有配对区间")
        return self


class Table(Frozen):
    origin: Hash
    kind: Literal["first", "pooled", "paired"]
    unit: Literal["正确数/样本数，差值为百分点"] = "正确数/样本数，差值为百分点"
    rows: list[Row] = Field(min_length=1, max_length=32)
    points: float | None = None
    # Unmatched old, unmatched new, changed, duplicate identifiers, missing identifiers.
    exclusions: Annotated[list[Count], Field(min_length=5, max_length=5)] | None = None

    @model_validator(mode="after")
    def _type(self):
        if any((r.cells is not None) != (self.kind == "paired") for r in self.rows):
            raise ValueError("表格口径不一致")
        if self.kind == "paired":
            if (
                self.points is not None
                or self.exclusions is None
                or any(self.exclusions[-2:])
                or len(self.rows) > 2
            ):
                raise ValueError("配对缺失信息不完整")
        elif (
            self.points is None
            or self.exclusions is not None
            or any(not r.weight for r in self.rows)
        ):
            raise ValueError("分层权重缺失")
        else:
            pooled = self.kind == "pooled"
            total = sum(r.before[1] + (r.after[1] if pooled else 0) for r in self.rows)
            if any(
                r.weight != [r.before[1] + (r.after[1] if pooled else 0), total]
                for r in self.rows
            ):
                raise ValueError("分层分母不符")
            delta = sum(
                (r.after[0] / r.after[1] - r.before[0] / r.before[1])
                * r.weight[0]
                / total
                for r in self.rows
            )
            if abs(self.points - 100 * delta) > 0.00001:
                raise ValueError("分层差值与来源不符")
        return self


class Step(Frozen):
    position: Count
    evidence: Hash
    prediction: Hash
    references: list[Hash]
    opposition: list[Hash]
    finding: Short
    restriction: Short
    reviewed: bool
    charged_request: bool


class Paper(Frozen):
    evidence: Hash
    bibliography: Short
    level: Literal["abstract", "summary", "document", "workspace"]
    stance: Literal[
        "opposes",
        "supports",
        "method",
        "clue",
        "mismatch",
        "withdrawn",
        "correction",
        "review",
    ]
    conditions: Short
    page: Count | None = None
    paragraph: Count | None = None
    segment: Hash | None = None


class Attempt(Frozen):
    state: Short
    locator: Hash
    inputs: list[Hash]
    output: Hash | None = None
    target: Short
    program: Hash | None = None
    lines: Pair | None = None
    method: Short
    environment: Hash | None = None
    runtime: Short
    cost_micros: Count | None = None
    currency: Short


class Chapter(Frozen):
    version: Hash
    name: Short
    decision: Short
    deadline: Short
    alternatives: list[Short]
    current: Short
    next_step: Short
    limitations: list[Short]
    steps: list[Step]
    papers: list[Paper]
    attempts: list[Attempt]
    tables: list[Table]

    @model_validator(mode="after")
    def _traceable(self):
        ids = {s.evidence for s in self.steps if s.references}
        if len({s.position for s in self.steps}) != len(self.steps):
            raise ValueError("重复的研究步骤")
        for item in self.steps:
            if not set(item.opposition) <= set(item.references):
                raise ValueError("反例引用缺失")
        for job in self.attempts:
            if job.method:
                sql = methods.compile_select(job.method)
                if (
                    job.program != methods.validate_select(job.method, sql)
                    or job.lines != [1, len(sql.splitlines())]
                    or not job.environment
                ):
                    raise ValueError("方法版本不符")
            elif job.program or job.lines or job.environment:
                raise ValueError("方法标识缺失")
            if job.output:
                if job.state != "回执已核验" or len(job.inputs) != 2:
                    raise ValueError("产物缺少可核验回执或输入")
                ids.add(job.output)
        if any(t.origin not in ids for t in self.tables):
            raise ValueError("读数缺少来源")
        if any(
            bool(p.page) != bool(p.paragraph)
            or bool(p.segment) != bool(p.page)
            or (p.level in {"document", "workspace"}) != bool(p.page)
            or (p.stance in {"supports", "opposes", "method"} and not p.page)
            for p in self.papers
        ):
            raise ValueError("文献定位不完整")
        return self


class Appendix(Frozen):
    format: Literal["study-appendix/1"] = FORMAT
    scope: Literal["project", "question"]
    source: Hash
    partial: bool
    chapters: list[Chapter] = Field(min_length=1)
    missing: list[Short]
    review: Literal["可追溯来源", "待核对来源"]


def _step(t):
    return Step(
        position=t["position"],
        evidence=t["evidence"],
        prediction=t["prediction_digest"],
        references=[s["locator"] for s in t["sources"]],
        opposition=[s["locator"] for s in t["sources"] if s["counter"]],
        finding=public(t["interpretation"] or t["change"]),
        restriction=public(t["next"]),
        reviewed=t["reviewed"],
        charged_request=t["audit"]["charged_request"],
    )


def _paper(p):
    loc = p["location"] if p["verified"] else {}
    # Workspace-only items do not confer redistribution rights, even on local excerpts.
    ids = " ".join(str(i) for i in p["ids"].values())
    citation = (
        ids
        if "workspace" in p.get("sources", ()) or p["level"] == "workspace"
        else f"{p['title']} {p.get('year') or ''} {ids} {p.get('version', '')}"
    )
    return Paper(
        evidence=p["key"],
        bibliography=public(citation) or "仅限原工作区",
        level=p["level"],
        stance=p["stance"],
        conditions=public(p["conditions"]),
        page=loc.get("page"),
        paragraph=loc.get("paragraph"),
        segment=loc.get("segment"),
    )


def _attempt(a):
    plan = a.get("method") or {}
    env = plan.get("environment") or {}
    charge = a.get("charge") or {}
    return Attempt(
        state=a["label"],
        locator=a.get("locator") or digest(a),
        inputs=a.get("inputs", []),
        output=a.get("artifact"),
        target=public(a.get("target")),
        program=plan.get("source_digest"),
        lines=plan.get("lines"),
        method=plan.get("method", ""),
        environment=plan.get("environment_digest"),
        runtime=public(
            " ".join(
                str(env[k])
                for k in ("profile", "platform", "python", "sqlite")
                if k in env
            )
        ),
        cost_micros=charge.get("cost_micros"),
        currency=public(charge.get("currency")),
    )


def _tables(steps, analysis):
    for t in steps:
        if not (obs := t.get("observed")):
            continue
        yield Table(
            kind="first",
            origin=t["evidence"],
            points=obs["points"],
            rows=[
                Row(
                    group=public(r["name"]),
                    before=r["first"],
                    after=r["second"],
                    weight=[r["first"][1], obs["before"][1]],
                )
                for r in obs["groups"]
            ],
        )
    if not analysis:
        return
    if analysis["method"] == methods.STRATA:
        yield Table(
            kind="pooled",
            origin=analysis["artifact"],
            points=analysis["points"],
            rows=[
                Row(
                    group=public(r["stratum"]),
                    before=r["before"],
                    after=r["after"],
                    weight=r["weight"],
                )
                for r in analysis["table"]
            ],
        )
    else:
        yield Table(
            kind="paired",
            origin=analysis["artifact"],
            exclusions=[
                analysis["excluded"][k]
                for k in (
                    "old_unmatched",
                    "new_unmatched",
                    "changed",
                    "duplicate_keys",
                    "missing_keys",
                )
            ],
            rows=[
                Row(
                    group=public(r.get("stratum") or "全部匹配"),
                    before=r["before"],
                    after=r["after"],
                    cells=[r[k] for k in ("both", "old_only", "new_only", "neither")],
                    points=r["points"],
                    interval=r["interval"],
                )
                for r in analysis["table"]
            ],
        )


def portable(report):
    if not report["chapters"]:
        raise ValueError("暂无可导出的研究判断")
    chapters = []
    for number, c in enumerate(report["chapters"], 1):
        steps = [t for t in c["steps"] if not t.get("unavailable")]
        forecast = c.get("forecast") or {}
        history = bool(steps)
        chapters.append(
            Chapter(
                version=c["version"],
                name=public(c["title"])
                if history
                else f"问题 {number}（缺少可移交依据）",
                decision=public(c["purpose"]) if history else "仅限本地",
                deadline=public(c["deadline"]),
                alternatives=[
                    public(v["explanation"] + "。" + v["prediction"])
                    for v in forecast.get("alternatives", [])
                ],
                current=public(c["change"]),
                next_step=public(c["next"]) if history else "",
                limitations=list(map(public, c["limits"])),
                steps=list(map(_step, steps)),
                papers=list(
                    map(_paper, (c.get("investigation") or {}).get("refs", []))
                ),
                attempts=list(map(_attempt, c["attempts"])),
                tables=list(_tables(steps, c["analysis"])),
            )
        )
    return Appendix(
        scope=report["scope"],
        source=report["binding"],
        partial=report["partial"],
        chapters=chapters,
        missing=[
            "用户附注与原始对话",
            "私有原件与逐行输入",
            "论文全文和摘录",
            "工作区路径及可用授权",
            "独立复跑记录",
        ],
        review=report["review"],
    )


def _line(value):
    return re.sub(r"([\\\x60*_\[\]<>{}|#~!])", r"\\\1", str(value))


def markdown(report):
    lines = [
        "# 科研专题报告",
        "",
        "范围为"
        + ("本题及关联问题" if report.scope == "question" else "课题内可见问题")
        + ("，部分依据缺失。" if report.partial else "。"),
        "复核状态为"
        + report.review
        + "。生成时间见 manifest.json。仅供阅读，未获复跑许可。",
        "未附" + "、".join(map(_line, report.missing)) + "。",
        "",
    ]
    for i, c in enumerate(report.chapters, 1):
        lines.extend(
            [
                f"## {i}. {_line(c.name)}",
                "",
                "待决定的事项为" + _line(c.decision),
                "复查期限为" + _line(c.deadline or "未指定"),
                "当前判断为" + _line(c.current),
                "下一步为" + _line(c.next_step or "待补足证据"),
                "",
            ]
        )
        lines.extend("- 限制　" + _line(x) for x in c.limitations)
        lines.extend("- 原预测　" + _line(x) for x in c.alternatives)
        lines.extend(["", "### 依据与反例", ""])
        for t in c.steps:
            lines.extend(
                [
                    f"- 第 {t.position} 步　{_line(t.finding)} {_line(t.restriction)}",
                    f"  - 引用 {t.evidence}　封存版本 {t.prediction}",
                    "  - 来源 " + "、".join(t.references),
                ]
            )
            if t.opposition:
                lines.append("  - 反例 " + "、".join(t.opposition))
        for ref in c.papers:
            loc = f"第 {ref.page} 页第 {ref.paragraph} 段" if ref.page else "未引用原文"
            lines.extend(
                [
                    f"- {_line(ref.bibliography)}　{loc}　{_line(ref.stance)}",
                    f"  - {_line(ref.conditions)}　{ref.evidence}",
                ]
            )
        for a in c.attempts:
            cost = (
                "未结算"
                if a.cost_micros is None
                else f"{a.cost_micros} 微单位 {_line(a.currency)}"
            )
            lines.extend(["", f"- {_line(a.state)}　{cost}　{a.locator}"])
            if a.method:
                lines.extend(
                    [
                        f"  - {_line(methods.REGISTRY[a.method].title)}　{_line(a.runtime)}",
                        f"  - 程序 {a.program}　第 {a.lines[0]} 至 {a.lines[1]} 行。环境 {a.environment}",
                    ]
                )
            if a.output:
                lines.append("  - 产物 " + a.output)
        for t in c.tables:
            name = {
                "first": "按第一批构成比较",
                "pooled": "按两批合并构成比较",
                "paired": "仅在成功配对中比较",
            }[t.kind]
            lines.extend(
                [
                    "",
                    "### " + name,
                    "",
                    "引用 " + t.origin,
                    "",
                    "|分组|第一批正确数/样本数|第二批正确数/样本数|权重或差值|",
                    "|---|---:|---:|---:|",
                ]
            )
            for r in t.rows:
                info = (
                    f"{r.points:+.2f} 个百分点"
                    if r.weight is None
                    else f"{r.weight[0]}/{r.weight[1]}"
                )
                lines.append(
                    f"|{_line(r.group)}|{r.before[0]}/{r.before[1]}|{r.after[0]}/{r.after[1]}|{info}|"
                )
            if t.points is not None:
                lines.extend(["", f"标准化变化 {t.points:+.2f} 个百分点。"])
            if t.exclusions is not None:
                lines.extend(
                    [
                        "",
                        "旧版未匹配、新版未匹配、条件改变、重复标识、缺失标识依次为 "
                        + "、".join(map(str, t.exclusions))
                        + "。",
                    ]
                )
        lines.extend(["", "章节版本 " + c.version, ""])
    return "\n".join(lines) + "\n"


def files(report):
    data = report.model_dump(mode="json")
    tables = {c["version"]: c["tables"] for c in data["chapters"]}
    if len(tables) != len(data["chapters"]):
        raise ValueError("专题报告章节重复")
    return {
        "study/report.md": markdown(report),
        "study/report.json": canonical_json(data) + "\n",
        "study/tables.json": canonical_json(tables) + "\n",
    }


def marker(report):
    return {
        "format": FORMAT,
        "digest": digest(report.model_dump(mode="json")),
        "file": "study/report.json",
        "read_only": True,
    }


def inspect_study(root, manifest):
    folder = root / "study"
    if not folder.exists() and "study_report" not in manifest:
        return None
    try:
        appendix = Appendix.model_validate(
            json.loads((folder / "report.json").read_text(encoding="utf-8"))
        )
        expected = files(appendix)
        if (
            marker(appendix) != manifest["study_report"]
            or appendix.source != manifest["source_digest"]
            or {p.name for p in folder.iterdir()}
            != {path.split("/")[-1] for path in expected}
            or any(
                (root / path).read_bytes() != value.encode()
                for path, value in expected.items()
            )
        ):
            raise ValueError()
    except (
        OSError,
        KeyError,
        ValueError,
        TypeError,
        IndexError,
        ArithmeticError,
        RecursionError,
    ) as exc:
        raise ValueError("专题报告或引用校验未通过") from exc
    return appendix.model_dump(mode="json")
