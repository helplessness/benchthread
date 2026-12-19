"""Host procedures for local recovery and the archived isolated comparison benchmark."""
from __future__ import annotations

import re
import time
from dataclasses import dataclass

from .observations import digest

# An earlier opt-in did not authorise storing model-written experience.
EDITION = 7
STEPS = {
    "partition": "先按请求中的对象和条件区分有效、排除和无法判断的记录，再汇总。不要把缺值当成零。",
    "crosscheck": "用另一种分组或从结果反推，独立核对总量、单位和边界。若结果不一致，回到原始记录定位差异。",
    "align": "先确定各材料中指向同一对象的字段，逐一对齐。区分只在一侧出现、发生变化和没有变化的对象。",
    "trace": "从所求结论反推必需的前提，逐项在已有材料中找依据。不要从一个子集推断整个群体。",
    "counterexample": "在已有材料中主动找一个会使结论不成立的例外，核对否定、时间范围和适用条件。",
    "contract": "交付前按用户要求检查字段、类型、顺序和输出范围，只提交要求的内容。",
    "isolate": "先定位上次失败的原因，找出一个可验证的最小前提。保留已完成的工作，前提没变就不要原样重试。",
    "switch": "停止无新信息的重复调用。找出尚未满足的一个条件，在已有权限内换一条可验证的路径。",
    "resume": "从最近一次有实际回执的步骤继续，只处理未完成的部分。若缺少必要输入，明确指出缺口。",
    "artifact": "核对目标文件的实际内容及约束，并用已有的独立检查确认变更。区分未验证、验证失败和通过。",
    "reply": "用户要的是聊天交付。材料齐全时直接在最终答复交付所需内容，不要用进度或完成检查点代替答复。若确实缺材料，说明缺口。",
}
RETENTION = 30 * 86400
MAX_COMPARISONS = 4
MAX_STEPS = 3
_NUMERIC = re.compile(r"汇总|计算|统计|总计|总额|总量|合计|平均|占比|总数|总时|差额|累计|总价|"
                      r"\b(?:total|calculate|average|median|sum|count|percent|aggregate)\b", re.IGNORECASE)
_COMPARISON = re.compile(r"对比|对照|核对|比对|比较|交叉|差异|核验|合并|匹配|对账|冲突|"
                         r"\b(?:compare|reconcile|diff|match|verify|join)\b", re.IGNORECASE)
_CONDITIONS = re.compile(r"符合|至少|不超过|同时|排除|筛选|条件|依据|是否|判断|优先|"
                         r"\b(?:exclude|filter|according|only if|where|eligible|must)\b", re.IGNORECASE)
_DATA = re.compile(r"\.(?:csv|tsv|jsonl|xlsx?|parquet)\b|\b(?:csv|tsv|spreadsheet)\b|数据表|表格|工作表", re.IGNORECASE)
# A list of output keys describes the response shape, not the source domain.
# Only remove bare identifiers from the *family label*. Source requirements,
# explicit paths, user prompts and evidence checks always use the full request.
_FIELD_NAMES = re.compile(
    r"(?:顶层|字段名?|键名?|列名|(?:fields?|keys?|columns?)\b)\s*"
    r"(?:(?:只有|仅含|只含|包括|恰好|分别是|为|are|include|:|：)\s*){0,2}"
    r"[a-z_][a-z0-9_]*(?:\s*[、,，]\s*[a-z_][a-z0-9_]*)+(?![a-z0-9_./-])",
    re.IGNORECASE | re.ASCII,
)
_RESEARCH = re.compile(r"\b(?:doi|pubmed|arxiv|citations?|wiki|papers?|pdf)\b|题录|文献|论文|引文|原文|摘要|引用", re.IGNORECASE)
_FILE = re.compile(r"\.[a-z0-9]{1,8}\b|本地|文件|表格|工作区|只读|\b(?:workspace|file|read.only)\b", re.IGNORECASE)
_OUTPUT = re.compile(r"(?:返回|输出|交付|回复|回答|给出|结果|格式|return|respond|output|reply).{0,24}?\bjson\b"
                     r"|\bjson\b.{0,16}(?:对象|数组|返回|输出|回答|回复|object|array|only)", re.IGNORECASE | re.ASCII)


def local_material(query):
    """A local file is not a citation. Named paper and Wiki checks remain separate."""
    return bool(_FILE.search(query) and not _RESEARCH.search(query))


def family(query, fallback):
    query = _FIELD_NAMES.sub("", query)
    if _RESEARCH.search(query):
        return fallback
    if _DATA.search(query) or (_NUMERIC.search(query) and _FILE.search(query)):
        return "structured_data"
    if re.search(r"\.(?:py|sql|tsx?|jsx?|go|rs|java)\b|代码|脚本|编程|调试|重构", query, re.IGNORECASE):
        return "coding"
    if local_material(query) and fallback in {"coding", "paper_pdf", "execution", "general"}:
        return "local_document"
    return fallback


def operation(query):
    if _NUMERIC.search(query):
        return "aggregate"
    if _COMPARISON.search(query):
        return "compare"
    if _CONDITIONS.search(query):
        return "reason"
    return ""


def wants_json(query):
    return bool(_OUTPUT.search(query))


def render(recipe):
    return "\n".join("- " + STEPS[key] for key in recipe)


@dataclass(frozen=True)
class Choice:
    phase: str
    recipe: tuple[str, ...] = ()
    parent: tuple[str, ...] = ()


def recent(state, environment, task, cue, *, now=None):
    """One scoped, versioned history; never accept text from a persisted strategy."""
    if not environment or not state.get("active"):
        return []
    now = time.time() if now is None else now
    return [r for r in state.get("experiments", ())
            if r["version"] == state["active"] and r["environment"] == environment
            and r["task"] == task and r["cue"] == cue and 0 <= now - r["at"] <= RETENTION
            and r["result"] not in {"shadow", "reserved"}]


def _variants(cue, structured, parent=()):
    """Compose edits from the current failure, retaining a useful part of an earlier attempt."""
    paths = {
        "aggregate": ("partition", "crosscheck", "trace"),
        "compare": ("align", "counterexample", "trace"),
        "reason": ("trace", "counterexample", "partition"),
        "failed_tool": ("isolate", "resume", "switch"),
        "stalled": ("isolate", "switch", "resume"),
        "repeat": ("switch", "resume", "isolate"),
        "artifact": ("artifact", "isolate", "resume"),
        "handoff": ("reply", "trace", "resume"),
    }
    first, second, third = paths[cue]
    tail = ("contract",) if structured else ()
    candidates = [(first, *tail), (second, *tail), (first, second, *tail), (third, *tail)]
    if parent:
        # Mutate a near miss instead of spending repeatedly on the same failed program.
        extra = next(key for key in (second, third, first) if key not in parent)
        candidates.insert(0, (parent[0], extra, *tail))
    return list(dict.fromkeys(candidates))


def choose(rows, cue, material, *, structured=False, local=False):
    """Hold the first winner fixed for the NEXT distinct task. Never train on that task first."""
    tried, seen, successes = set(), set(), {}
    rejected, ties = set(), set()
    parent = ()
    for row in rows:
        if row["outcome"] == "unrated":
            continue
        candidate = tuple(row["recipe"])
        if not candidate or ("contract" in candidate) != structured:
            continue
        identity = row["sample"]
        if identity in seen:
            continue
        seen.add(identity)
        # A replay or a renamed copy is not validation data.
        if identity == material:
            return Choice("duplicate")
        result, outcome = row["result"], row["outcome"]
        if result == "tie":
            ties.add(candidate)
        if (result in {"loss", "expensive"} or outcome == "unresolved" and row["delivered"]
                or row["phase"] == "validate" and result != "win"):
            rejected.add(candidate)
        elif outcome == "verified" and result in {"win", "local"} and row["delivered"]:
            successes.setdefault(candidate, []).append(row)
        if result in {"tie", "win"} and outcome != "unresolved" and not local:
            parent = candidate
        if result != "reused":
            tried.add(candidate)
    for candidate, wins in successes.items():
        if candidate in rejected:
            continue
        if local:
            # This is a recovery preference, never a measured win against native.
            return Choice("local", candidate)
        discovered = next((r for r in wins if r["phase"] == "discover"), None)
        if discovered:
            confirmed = any(r["phase"] == "validate" and r["at"] > discovered["at"]
                            and r["sample"] != discovered["sample"] for r in wins)
            if confirmed:
                return Choice("reuse", candidate, candidate)
            if len(seen) < MAX_COMPARISONS:
                return Choice("validate", candidate, candidate)
    if not local and (len(seen) >= MAX_COMPARISONS or len(ties) >= 2):
        return Choice("native")
    if local and len(rejected) >= 2:
        return Choice("native")
    # Native (empty program) always competes in an answer comparison; a tie keeps native.
    for candidate in _variants(cue, structured, parent):
        if candidate not in tried | rejected:
            return Choice("local" if local else "discover", candidate, parent)
    return Choice("native")


def release_id(report):
    return digest([EDITION, report, STEPS, MAX_COMPARISONS])[:32]
