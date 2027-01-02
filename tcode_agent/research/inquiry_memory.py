"""Scope-local evidence selection. Read only frozen, validated stage summaries and original records."""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, replace

from . import history_relations as links
from . import history_science as science
from .decision_schema import SCOPE_WHERE
from .decision_store import Conflict, digest
from .history_sources import UNSAFE, Source, normalize

MAX_LIVE = 8
# The signed discovery can already contain eight references. Keep its two
# later, deterministic grouped readings local, outside the model envelope.
MAX_LOCAL = MAX_LIVE + 2
MAX_STAGES = 24
MAX_CANDIDATES = 24
_GROUP = (
    r"(?:来源|组别|组|设备|group|source)\s*([甲乙丙丁A-Za-z])(?:组)?"
    r"\s*(?:正确数|答对|正确|correct)\s*[:=为]?\s*(\d{1,9})\s*/\s*(\d{1,9})"
)
_FULL = re.compile(
    r"\s*" + _GROUP + r"(?:\s*[,;、。\n]\s*" + _GROUP + r"){1,7}\s*[.。]?\s*",
    re.IGNORECASE,
)
_PAIR = re.compile(_GROUP, re.IGNORECASE)
_DERIVED = re.compile(
    r"(研究简报|系统简报|派生判断|模型总结|自动总结|模型推断|模型建议|翻译自|译自|转载自|摘要转述|"
    r"research digest|model summary|translated from|copied from)",
    re.IGNORECASE,
)
_CONDITIONS = re.compile(
    r"(标签版本|标签定义|样本范围|样本批次|采样时段|采样窗口|测量窗口|测量时段|批次编号|数据集|单位|评测口径|"
    r"sampling window|measurement window|label version|dataset|unit)"
    r"\s*[:=为]?\s*([a-zA-Z0-9_.\-]+|[\u3400-\u9fff]{1,12})",
    re.IGNORECASE,
)


def conditions(source):
    return tuple(
        sorted(
            (normalize(k), normalize(v)) for k, v in _CONDITIONS.findall(source.text)
        )
    )


def conflict(a, b):
    if a.subject and b.subject and normalize(a.subject) != normalize(b.subject):
        return "subject"
    if conditions(a) != conditions(b):
        return "conditions"
    return science.incompatible(a, b)


def _same_measurement(a, b):
    if (
        a.role != b.role
        or not links.identity(a)
        or links.identity(a) != links.identity(b)
    ):
        return False
    if a.record.get("metric") and b.record.get("metric"):
        return normalize(a.record["metric"]) == normalize(b.record["metric"])
    return a.metadata()["topic"] == b.metadata()["topic"]


def _context_gap(originals, addition):
    """Compare only measurements of the same object. Report field names, never infer a cause."""
    changed = set()
    for src in originals:
        if not _same_measurement(src, addition):
            continue
        different = {
            name for name, _ in set(conditions(src)) ^ set(conditions(addition))
        }
        if not different and science.incompatible(src, addition):
            different.add("评测条件")
        changed.update(different)
    return sorted(changed)


def family(src):
    counts = science._counts(src)
    if counts:
        return digest(["groups", counts, conditions(src), src.critical])
    return digest([src.role, src.essence, conditions(src)])


def independent(items):
    """A related document is a locator. Neither a second locator nor derived text is another vote."""
    roots, facts = set(), set()
    for src in items:
        ref = src.ref()
        fact = family(src)
        if (
            src.derived
            or _DERIVED.search(src.text)
            or ref["root"] in roots
            or fact in facts
        ):
            continue
        roots.add(ref["root"])
        facts.add(fact)
        yield src


def _archive(db, s, original):
    """Bind to the frozen run, never a current run, filename, draft result, input, or sibling task."""
    if original.role != "report" or original.locator.get("kind") != "experiment":
        return []
    # Only project the allowed scalar fields. Raw run JSON also contains inputs,
    # local directories, and material that does not belong to this purpose.
    fields = db.execute(
        f"""WITH source AS (
              SELECT workflow_run_id AS run,run_snapshot_json AS snap,metrics_json AS metrics
              FROM research_experiments WHERE {SCOPE_WHERE} AND experiment_id=?
              AND workflow_run_id<>'' AND frozen_at=? AND json_valid(run_snapshot_json)
              AND json_valid(metrics_json) AND length(run_snapshot_json)<=1048576)
            SELECT run,json_extract(snap,'$.workflow_run_id'),json_extract(snap,'$.status'),
                   json_extract(st.value,'$.stage_id'),json_extract(st.value,'$.status'),
                   json_extract(st.value,'$.result_summary'),json_type(st.value,'$.validation.ok'),
                   (SELECT json_type(m.value,'$.ok') FROM json_each(metrics) m
                    WHERE m.key=json_extract(st.value,'$.stage_id') AND m.type='object')
            FROM source JOIN json_each(snap,'$.stages') st WHERE st.type='object' LIMIT ?""",
        (*s.scope, original.locator["id"], original.observed_at, MAX_STAGES + 1),
    ).fetchall()
    if len(fields) > MAX_STAGES:
        return [("", "", "coverage")]
    results = []
    seen = set()
    for run, snap, status, stage, state, text, valid, confirmed in fields:
        if (
            digest(run) != original.root
            or snap != run
            or status != "completed"
            or state != "committed"
            or valid != "true"
            or confirmed != "true"
            or not isinstance(stage, str)
            or not stage
            or len(stage) > 128
            or not isinstance(text, str)
            or not 0 < len(text) <= 2048
        ):
            continue
        if stage in seen:
            return [("", "", "ambiguous")]
        seen.add(stage)
        raw = unicodedata.normalize("NFKC", text)
        if UNSAFE.search(raw) or _DERIVED.search(raw):
            continue
        if not _FULL.fullmatch(raw):
            # Never combine fragments of unmatched prose, percentages, or a
            # truncated table. A stated incompatibility is a reason to stop.
            if _PAIR.search(raw) and _CONDITIONS.search(raw):
                results.append((digest([run, stage]), digest(raw), "incompatible"))
            continue
        pairs = _PAIR.findall(raw)
        hits = {k: int(v) for k, v, _ in pairs}
        sizes = {k: int(n) for k, _, n in pairs}
        facts = science._counts(original)
        if not facts:
            continue
        key = digest([run, stage])
        if (
            len(hits) != len(pairs)
            or sizes != facts[2]
            or sum(hits.values()) != facts[0]
            or any(hits[name] > sizes[name] for name in hits)
            or facts[3]
            and hits != facts[3]
        ):
            results.append((key, digest(raw), "incompatible"))
            continue
        results.append((key, digest(raw), hits))
    return sorted(results)


def archive(db, s, src):
    matches = _archive(db, s, src)
    proof = digest([src.ref(), matches])
    if not matches:
        return src, proof, ""
    if any(not isinstance(x[2], dict) for x in matches):
        return src, proof, next(x[2] for x in matches if isinstance(x[2], str))
    if len({digest(x[2]) for x in matches}) != 1:
        return src, proof, "ambiguous"
    _, _, hits = matches[0]
    k, n, sizes, old = science._counts(src)
    if old:
        return src, proof, ""
    # Keep original identity, qualifications, observation time and provenance.
    # Match the native grammar without turning a second reading into a second sample.
    text = f"总体正确数 {k}/{n}，" + "，".join(
        f"来源{g} {hits[g]}/{sizes[g]}" for g in sizes
    )
    record = dict(src.record, signature=src.essence)
    enriched = replace(src, text=text + "。", record=record)
    if science._counts(enriched) != (k, n, sizes, hits):
        return src, proof, "incompatible"
    return enriched, proof, ""


def verify(reader, bundle):
    refs = bundle.get("refs", ())
    if not 1 <= len(refs) <= MAX_LOCAL:
        raise Conflict("依据数量不符")
    sources = reader.verify(refs[:MAX_LIVE])
    if len(refs) > MAX_LIVE:
        sources = [*sources, *reader.verify(refs[MAX_LIVE:])]
    by_id = {src.ident: src for src in sources}
    for key, stamp in bundle.get("proofs", {}).items():
        if key not in by_id or archive(reader.db, reader.s, by_id[key])[1] != stamp:
            raise Conflict("原归档或分组汇总已更正，暂停使用旧判断")
    if bundle.get("objects") and bundle["objects"] != [
        links.identity(src) for src in sources
    ]:
        raise Conflict("原件的适用范围已变化")
    return sources


def bundle(items, proofs=None):
    return {
        "refs": [x.ref() for x in items],
        "proofs": proofs or {},
        "objects": [links.identity(x) for x in items],
    }


@dataclass
class Evidence:
    items: list[Source]
    bundle: dict
    result: dict
    counter: list[str]
    retrieved: bool
    blocked: str = ""

    def signature(self):
        observed = self.result.get("observed")
        return digest(
            [
                self.result.get("reason"),
                observed,
                self.result.get("reading"),
                self.blocked,
                sorted({family(x) for x in self.items}),
                sorted(family(x) for x in self.items if x.ident in self.counter),
            ]
        )


def _opponents(reader, locked, prior):
    # A previous counterexample is mandatory, even outside the current window.
    keys, pairs = set(), []
    if prior:
        for src in verify(reader, prior):
            if src.ident not in keys:
                pairs.append(src)
                keys.add(src.ident)
    for key in sorted(set(filter(None, map(links.identity, locked)))):
        for src, _ in links.related(
            reader, links.opposition(key), domains=reader.h["sources"], limit=9
        ):
            if src.ident not in keys and src.critical:
                pairs.append(src)
                keys.add(src.ident)
    return list(independent(pairs))


def _hold(reason, references):
    return {
        "status": "review",
        "reason": reason,
        "refs": references,
        "summary": {
            "counter": "找到适用范围相同的反例，暂不采用单边解释。",
            "coverage": "关键依据超出单次可核对的范围，暂不归因。",
            "ambiguous": "同一批次出现不同分组结果，暂不合并。",
            "incompatible": "样本、版本或读数未能对齐，暂不归因。",
        }.get(reason, "原件需要重新核对。"),
    }


def collect(reader, row, locked, projected, prior=None):
    from . import follow_review

    base = json.loads(row["baseline"])
    grouped = json.loads(row["rule"])["kind"] == "composition"
    items, proofs = list(locked), {}
    ids = {src.ident for src in items}
    result = projected.copy()
    direct = projected.get("refs") or []
    details = reader.verify(direct) if direct else []
    opposed = _opponents(reader, locked, prior)
    blocked = ""
    retrieved = False
    matched = []
    if grouped and len(locked) >= 2:
        if conflict(*locked[:2]) or any(
            _DERIVED.search(x.text) or x.derived for x in (*locked[:2], *details)
        ):
            blocked = "incompatible"
        if result.get("observed") and (
            len(details) != 2
            or any(
                conflict(original, actual)
                for original, actual in zip(locked[:2], details)
            )
        ):
            blocked = "incompatible"
        candidates = []
        for original in locked[:2]:
            src, stamp, problem = archive(reader.db, reader.s, original)
            proofs[original.ident] = stamp
            if problem:
                blocked = problem
            retrieved |= src is not original
            candidates.append((src, base["research_history_sources"]))
            term = links.comparison_term(original)
            additional = links.related(
                reader, term, domains=reader.h["sources"], limit=MAX_CANDIDATES + 1
            )
            for other, seq in additional:
                if (
                    other.ident == original.ident
                    or other.derived
                    or _DERIVED.search(other.text)
                ):
                    continue
                if conflict(original, other):
                    if science._counts(other) and science._counts(other)[3]:
                        blocked = "incompatible"
                        matched.append(other)
                    continue
                candidates.append((other, seq))
        if not blocked and result["reason"] not in {
            "incompatible",
            "coverage",
            "ambiguous",
        }:
            alternate = follow_review._counts(
                row, locked, candidates, base["research_history_sources"]
            )
            if alternate.get("observed"):
                if (
                    result.get("observed")
                    and alternate["observed"] != result["observed"]
                ):
                    blocked = "incompatible"
                elif not result.get("observed"):
                    result = alternate
                    details = reader.verify(result["refs"])
                    if retrieved:
                        result["basis"] = "两批已归档的分组汇总"
            elif alternate["reason"] in {"ambiguous", "incompatible", "coverage"}:
                blocked = alternate["reason"]
        if result.get("reason") in {"incompatible", "coverage", "ambiguous"}:
            blocked = result["reason"]
    else:
        prior_facts = {family(src) for src in locked}
        for key in sorted(set(filter(None, map(links.identity, locked)))):
            others = links.related(
                reader, key, domains=reader.h["sources"], limit=MAX_CANDIDATES + 1
            )
            roots = {x.ref()["root"] for x in locked}
            for other in independent(x for x, _ in others):
                if (
                    other.ident in ids
                    or other.ref()["root"] in roots
                    or family(other) in prior_facts
                ):
                    continue
                if any(_same_measurement(a, other) for a in locked):
                    matched.append(other)
                    retrieved = True
                    break
        # A prior, unused observation can complete a relationship without a new upload.
        # Do not present different windows, labels or units as comparable results.
        if matched and result["reason"] == "missing":
            result = {
                "status": "review",
                "reason": "new_record",
                "summary": "旧材料里还有相关记录，需先核对适用条件。",
                "refs": [x.ref() for x in matched],
            }
    counters = []
    known = {family(x) for x in items}
    # Never evict a constraint or a counter to fit a late result. Only a
    # complete, non-conflicting local comparison may use the extra pair.
    local_result = (
        grouped
        and result.get("observed")
        and len(details) == 2
        and not (blocked or opposed or matched)
    )
    capacity = MAX_LOCAL if local_result else MAX_LIVE
    for src in (*opposed, *details, *matched):
        if src in opposed and src.ident not in counters:
            counters.append(src.ident)
        if src.ident in ids:
            continue
        if family(src) in known and src not in details:
            continue
        if len(items) >= capacity:
            blocked = "coverage"
            break
        known.add(family(src))
        ids.add(src.ident)
        items.append(src)
    # Retain the existing choice between two readable, ambiguous originals.
    explicit_choice = (
        result.get("options")
        and not counters
        and blocked == "ambiguous"
        and not retrieved
    )
    if not grouped and not (blocked or counters) and (details or matched):
        gaps = sorted(
            {k for src in (*details, *matched) for k in _context_gap(locked, src)}
        )
        if gaps:
            blocked = "incompatible"
            result = _hold(blocked, [src.ref() for src in items[len(locked) :]])
            result["basis"] = "、".join(gaps[:3]) + "不同或记录不全，暂不合并这些结果。"
    elif (blocked or counters) and not explicit_choice:
        result = _hold(
            blocked or "counter", [x.ref() for x in items if x.ident in counters]
        )
    packet = bundle(items, proofs)
    return Evidence(
        items, packet, result, [c for c in counters if c in ids], retrieved, blocked
    )
