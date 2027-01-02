"""Bounded comparison of old decisions, explicitly defined terms, failures and later controls.

The model view is assembled independently from the permitted originals. Ranking can
identify another document to check, never supply a number or turn an alias into a fact.
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from itertools import combinations

from . import history_science as science
from .decision_schema import SCOPE_WHERE
from .followups import enabled
from .history_relations import _tag, definitions, keys, method_fields
from .history_sources import excerpt, normalize, subject_head
from .knowledge_search import rank_weight
from .schema import schema_version

OBSERVED = {"measurement", "observation", "report"}
CONTEXT = {"constraint", "intent", "hypothesis", "known", "counter"}
_REASON = {
    "original_unit": "同一原始对象可能有多份记录。原始标识可用于核对分组，尚不能据此认定有重叠。",
    "terminology": "两份记录用了不同名称，已有定义可以核对是否指向同一对象。",
    "assumption": "后来的观察可能限制了原先假设的适用范围。",
    "recurrent": "几次失败可能共享一个条件。还要对照同条件的成功记录。",
    "shared_factor": "多批记录显示一个共同变化的条件，需要核对独立对照。",
    "transfer": "已有记录提过类似的核对方法，需在本题单独检验。",
}
_HINT = {
    "original_unit": "核对按文件分组与按原始对象分组的区别。先核对是否有重叠，不假定存在泄漏。",
    "terminology": "用原文定义核对异名对象与观测口径。词义相近不能证明同一对象。",
    "assumption": "找原假设成立所需的条件，用后来不相符的记录设计反证检查。",
    "recurrent": "保留失败与成功对照。失败日志不等于阴性测量，没有暴露次数不判断失败率。",
    "shared_factor": "比较多份记录可能共有的条件，指出还需控制的共同变化。不能据此定因。",
    "transfer": "只借用检查方法，在本课题独立检验。不得迁移原来的结论。",
}
_PRIOR = re.compile(
    r"长期|一直|历来|假定|假设|一贯|原先|原以为|assum|historical", re.IGNORECASE
)
_METHOD = re.compile(
    r"借鉴|迁移|其他领域|另一个课题|异领域|transfer method", re.IGNORECASE
)
_SHARED = re.compile(
    r"共同因素|同时改变|反复出现|多次出现|同步变化|多批次|shared factor", re.IGNORECASE
)


_SAME_PAGE = re.compile(
    r"(?:同(?:一|个)?页|原页|同一原件|同一书页|原始页|same page|original page)",
    re.IGNORECASE,
)
_COPIES = re.compile(
    r"扫描|翻拍|重拍|多次|两遍|扫[过了]?[两多]|不同版本|副本|rescann|duplicate",
    re.IGNORECASE,
)
_DISJOINT = re.compile(
    r"(?:已|确认|核实|明确).{0,36}(?:不重[合叠]|无交[集叉]|无重[合叠]|互斥|未跨组|没有重[合叠])"
)
_NO_KEYS = re.compile(
    r"(?:丢失|未保留|没有保留|缺少|无法|不可|未记录|仅剩|只剩|只有文件名|仅文件名)"
    r".{0,15}(?:识别|辨认|确认|对应|标识|编号|文件名|页码|馆藏号|原页)"
)
_COUPLED = re.compile(
    r"(?:始终|总是|只能|每次都|必然)(?:同时|一起|同步)(?:出现|发生|变化|改变)|"
    r"(?:从没(?:有)?|从未|没有|无)(?:任何|一次|只改|仅改)?(?:单独|独立改变|只改变|只切换)|"
    r"从未分开|完全共线|always (?:co[- ]?occur|changed together)",
    re.IGNORECASE,
)

# A project name in a calendar entry does not supply a comparison condition.
# Check the whole excerpt before dropping the entry. A decision made at a
# meeting, a correction or a measurement with a date still has evidential value.
_ADMIN = re.compile(
    r"会务|会议|日程|议程|场地预约|签到|报销|交通安排|领取资料|预订|"
    r"\b(?:meeting|calendar|agenda|travel arrangements|room booking)\b",
    re.IGNORECASE,
)
_EVIDENCE = re.compile(
    r"核对|验证|干预|试验|实验|评测|样本|同期|同一|口径|控制|对照|校准|"
    r"测量|观测|读数|阈值|条件|方法|质疑|假设|结论|前提|偏差|比较|版本|"
    r"分[组层]|不符|冲突|异[常名]|假阳性|假阴性|失败|有效|无效|定义|简称|指标|"
    r"\d\s*(?:[/%％]|[a-zA-Z]{1,5}\b)|\b(?:tested|results?|controls?|replicates?|protocol|measurement)\b",
    re.IGNORECASE,
)
_WITHDRAWN = re.compile(
    r"(?:测量|数据|报告|结果|实验|评测|记录|原件|读数|文件|明细).{0,10}"
    r"(?:已撤回|已作废|已被撤销|不再有效|禁止使用)|\b(?:withdrawn|retracted) (?:measurement|results?|report)\b",
    re.IGNORECASE,
)
_INCOMPARABLE = re.compile(
    r"并非同一指标|不是同一指标|没有共同口径|无法统一(?:指标|口径|分母)|"
    r"(?:指标|分母|口径).{0,12}(?:不可比|不能比较|无法换算)|"
    r"\b(?:incompatible denominators|no common metric)\b",
    re.IGNORECASE,
)
_UNAVAILABLE = re.compile(
    r"(?:原件|原始|逐[条次个]|明细|条件|分组|记录).{0,12}"
    r"(?:不可读|不再保存|无法访问|不可用|已删除|缺失|未保留|已丢失)|"
    r"\b(?:source|original|raw|individual) (?:files?|data|records?).{0,8}(?:unavailable|missing|unreadable)\b",
    re.IGNORECASE,
)


def evidential(s):
    if s.role in OBSERVED and _WITHDRAWN.search(s.text):
        return False
    return bool(
        s.role not in ("report", "constraint", "intent")
        or s.critical
        or not _ADMIN.search(s.text)
        or science.stakes(s.text)
        or _EVIDENCE.search(s.text)
        or _INCOMPARABLE.search(s.text)
        or _UNAVAILABLE.search(s.text)
    )


def material_window(reader, originals, domains):
    """One authorized expansion shared by pair formation and specialized checks."""
    if not enabled(14) or not domains or schema_version(reader.db) < 31:
        return originals, originals
    seeds = [s for s in originals if evidential(s)]
    if not any(s.role in OBSERVED | {"constraint", "failure"} for s in seeds):
        return seeds, seeds
    group = [s for s in _expand(reader, seeds, set(domains)) if evidential(s)]
    if not group:
        # A missing original or a critical overflow is never permission to use
        # the conveniently shorter set. Plain non-research pages were removed above.
        return [], []
    heads = {h for s in seeds if s.role in OBSERVED and (h := subject_head(s.text))}
    paired = [
        s
        for s in group
        if s.role != "method"
        and (
            s in seeds or s.critical or (heads and any(_mentions(s, h) for h in heads))
        )
    ]
    return paired, group


def page_keys(text):
    """A page index without the holding identifier is not unique across works."""
    if _NO_KEYS.search(text) or _DISJOINT.search(text):
        return ()
    for field in ("原页编号", "原页标识", "原始对象编号", "唯一页号"):
        if field in text:
            return (field,)
    volume = next(
        (name for name in ("馆藏号", "馆藏编号", "书目编号", "档案号") if name in text),
        None,
    )
    page = next((name for name in ("页码", "原页号", "页序") if name in text), None)
    version = next((name for name in ("版次", "版本号") if name in text), None)
    return (volume, page) + ((version,) if version else ()) if volume and page else ()


def page_design(text):
    return bool(
        _SAME_PAGE.search(text)
        and _COPIES.search(text)
        and re.search(r"分组|划分|跨组|拆分|训练集|测试集|随机分|留出", text)
    )


def gap(sources):
    """Check the actual packet, including secondary paths for the same observation."""
    if not enabled(14):
        return ""
    pages = " ".join(s.text for s in sources if s.role == "constraint")
    if _INCOMPARABLE.search(pages):
        return "incomparable"
    observed = [s for s in sources if s.role in OBSERVED and not s.derived]
    raw = " ".join(s.text for s in observed) + " " + pages
    if _COUPLED.search(raw):
        return "confounded"
    identity = page_design(raw) or (
        _SAME_PAGE.search(pages) and re.search(r"馆藏|书目|档案|指认|扫描|文件名", raw)
    )
    if identity and (len(observed) < 2 or not page_design(raw) or not page_keys(pages)):
        return "object_identity"
    lone = len(observed) == 1 and not any(
        s.role in ("failure", "counter") for s in sources
    )
    if lone and (
        _PRIOR.search(pages)
        or _UNAVAILABLE.search(pages)
        or any(definitions(pages))
        or re.search(r"(?:不(?:是|再)|并非|歧义|简称|缩写).{0,10}[A-Z]{2,}", pages)
    ):
        return "unconfirmed"
    if (
        not pages
        and re.search(r"裁框|取景框|定位框", raw)
        and not re.search(
            r"偏移|调整|移[动位]|框[变改]|两套|同一帧|对照|原位置|新旧", raw
        )
    ):
        return "unconfirmed"
    return ""


def hint(purpose):
    return _HINT.get(purpose, "")


def why(purpose):
    return _REASON.get(purpose)


def _mentions(source, name):
    text = normalize(excerpt(source.text))
    if name.isascii():
        return (
            re.search(r"(?<![a-z0-9_-])" + re.escape(name) + r"(?![a-z0-9_-])", text)
            is not None
        )
    return name in text


def _neighbours(reader, link, domains):
    if not domains:
        return []
    db, s = reader.db, reader.s
    marks = ",".join("?" * len(domains))
    # Old first, recent first and counterexamples are distinct quotas.
    queries = [
        ("role IN ('failure','counter','known')", "ASC", 10),
        ("role IN ('constraint','intent','hypothesis')", "ASC", 6),
        ("role IN ('report','measurement','observation')", "ASC", 6),
        ("1", "DESC", 12),
    ]
    found = {}
    for cond, order, count in queries:
        rows = db.execute(
            f"""SELECT source_id,essence,role,tags FROM research_history_sources
            WHERE {SCOPE_WHERE} AND status='active' AND source_id IN
            (SELECT source_id FROM research_history_terms WHERE {SCOPE_WHERE}
            AND term=? AND domain IN ({marks}) AND {cond} ORDER BY sequence {order} LIMIT ?)
            ORDER BY sequence {order}""",
            (*s.scope, *s.scope, link, *sorted(domains), count),
        )
        for i, row in enumerate(rows, 1):
            priority = int(
                row[2] in ("known", "counter", "failure")
                or "counter" in json.loads(row[3])
            )
            item = (row[0], row[1], priority)
            found[item] = found.get(item, 0) + rank_weight(i)
    return found.items()


def _expand(reader, originals, domains):
    """Only one definitional hop. A common acronym alone is never a reason to compare."""
    data = {
        s.ident: s
        for s in originals
        if s.domain in domains and (s.role != "method" or "project" in domains)
    }
    scores = Counter()
    order = {}
    used = set()
    for hop in range(2):
        links = set()
        for s in data.values():
            if s.role == "constraint":
                for a, b in definitions(excerpt(s.text)):
                    links.update((_tag(a), _tag(b)))
            if not hop and s.role in OBSERVED | {"failure", "hypothesis", "intent"}:
                # A title is not an identity; it is excluded from semantic lookup.
                head = subject_head(s.text)
                if head:
                    links.add(_tag(head))
                if (
                    s.role in OBSERVED
                    and "knowledge" in domains
                    and "project" in domains
                ):
                    links.update(_tag(field) for field in method_fields(s.text))
                if re.search(r"\b[A-Z][A-Z0-9_-]{1,15}\b", s.text, re.ASCII):
                    links.update(keys(s)[1:] if s.subject else keys(s))
        pending = sorted(links - used)[:8]
        if not pending:
            break
        used.update(pending)
        for key in pending:
            for (sid, essence, priority), score in _neighbours(reader, key, domains):
                if sid not in data:
                    scores[sid] += score
                    order[sid] = (-priority, essence)
        ordered = sorted(scores, key=lambda k: (order[k][0], -scores[k], order[k][1]))
        if len(ordered) > 12 and order[ordered[12]][0]:
            return []
        for sid in ordered[:12]:
            row = reader.s.one(
                reader.db,
                "research_history_sources",
                "source_id=? AND status='active'",
                sid,
                required=False,
            )
            if not row:
                return []
            src = reader.read(json.loads(row["locator"]))
            if (
                not src
                or src.domain not in domains
                or src.version != row["source_version"]
            ):
                return []
            if src.role != "method" or "project" in domains:
                data[sid] = src
            del scores[sid]
    return list(data.values())


def _matches(items, definitions_by_name, name):
    return [
        src
        for src in items
        if _mentions(src, name)
        or any(_mentions(src, other) for other in definitions_by_name[name])
    ]


def _design(group, purpose, alias=None):
    from .history_review import Check, _known, _related

    unique = {}
    for src in group:
        key = src.root or src.essence
        if (
            key not in unique
            or unique[key].role not in OBSERVED
            and src.role in OBSERVED
        ):
            unique[key] = src
    original = sorted(unique.values(), key=lambda s: (s.observed_at or "", s.essence))
    observations = [s for s in original if s.role in OBSERVED and not s.derived]
    failures = [s for s in original if s.role == "failure" and not s.derived]
    decisions = [
        s
        for s in original
        if s.role == "intent" and science.stakes(s.text) and not s.derived
    ]
    constraints = [s for s in group if s.role == "constraint" and not s.derived]
    if (
        not decisions
        or not science.worthwhile(original)
        or not observations
        or not constraints
    ):
        return
    if purpose == "original_unit" and not page_design(
        " ".join(s.text for s in original)
    ):
        return
    if len({s.essence for s in observations}) < 2:
        return
    if purpose == "recurrent" and len({s.essence for s in failures}) < 2:
        return
    if purpose == "shared_factor" and len(observations) < 3:
        return
    markers = {"assumption": _PRIOR, "shared_factor": _SHARED}
    required = None
    if purpose in markers:
        required = next(
            (
                s
                for s in original
                if s.role in ("hypothesis", "constraint", "intent")
                and markers[purpose].search(excerpt(s.text))
            ),
            None,
        )
        if not required:
            return
    if purpose == "transfer":
        required = next(
            (s for s in original if s.role == "method" and _METHOD.search(s.text)), None
        )
        if not required:
            return
    old = []
    for src in original:
        if src.derived and src.role != "known" or src.record.get("counter_missing"):
            return
        if src.role == "known":
            old.append(src)
    for a, b in combinations(observations, 2):
        if a.essence == b.essence or science.incompatible(a, b):
            continue
        if purpose == "transfer" and not (
            method_fields(required.text) & method_fields(a.text) & method_fields(b.text)
        ):
            continue
        if alias:
            left, right, _ = alias
            if not (
                (_mentions(a, left) and _mentions(b, right))
                or (_mentions(b, left) and _mentions(a, right))
            ):
                continue
            if (
                a.subject
                and b.subject
                and a.subject != b.subject
                and {normalize(a.subject), normalize(b.subject)} != {left, right}
            ):
                continue
        elif not _related(a, b):
            continue
        if (
            purpose == "assumption"
            and required.observed_at
            and max(a.observed_at or "", b.observed_at or "") < required.observed_at
        ):
            continue
        required_refs = [a, b, decisions[0], alias[2] if alias else constraints[0]]
        if required:
            required_refs.append(required)
        required_refs.extend(s for s in original if s.critical)
        if purpose in ("shared_factor", "recurrent"):
            # A positive control is just as essential as a failure.
            required_refs.extend(observations)
        if len(constraints) > 1 and len({s.ident for s in required_refs}) < 8:
            required_refs.append(constraints[1])
        selected = {s.ident: s for s in required_refs}
        if (
            len(selected) > 8
            or any(s.derived for s in selected.values())
            or gap(tuple(selected.values()))
        ):
            return
        if purpose == "recurrent" and len(failures) + len(observations) > 8:
            return
        if _known(old, None, purpose, tuple(selected.values())) or old:
            return
        yield Check(purpose, tuple(selected.values()), ordered=purpose == "assumption")
        return


def _candidates(reader, group):
    """Unique bilingual definitions, or multiple observations sharing a distinctive subject."""
    from .history_vectors import page_order

    aliases = defaultdict(set)
    witnesses = {}
    for src in group:
        if src.role != "constraint" or src.derived:
            continue
        for a, b in definitions(excerpt(src.text)):
            aliases[a].add(b)
            aliases[b].add(a)
            witnesses[tuple(sorted((a, b)))] = src
    for (a, b), src in sorted(witnesses.items()):
        if len(aliases[a]) != 1 or len(aliases[b]) != 1:
            continue
        connected = _matches(group, aliases, a)
        if any(v.critical for v in group if v not in connected):
            continue
        yield from _design(connected, "terminology", (a, b, src))
    seen = set()
    for src in group:
        head = subject_head(src.text)
        if not head or head in seen or src.role not in OBSERVED:
            continue
        seen.add(head)
        connected = [v for v in group if _mentions(v, head)]
        if len(connected) < 4:
            continue
        if any(v.critical for v in group if v not in connected):
            continue
        connected = page_order(reader, connected)
        connected.extend(v for v in group if v.role == "method" and v not in connected)
        for purpose in (
            "original_unit",
            "assumption",
            "recurrent",
            "shared_factor",
            "transfer",
        ):
            yield from _design(connected, purpose)


def deeper(reader, originals, allowed):
    if (
        not enabled(14)
        or not allowed
        or schema_version(reader.db) < 31
        or not any(s.role in OBSERVED | {"constraint", "failure"} for s in originals)
    ):
        return
    # A definition is a retrieval aid only if the definition itself is permitted.
    # A hidden counter can suppress a request, but cannot cause one to be made.
    group = originals
    if len(group) < 4:
        return
    seen = set()
    for check in _candidates(reader, group):
        if check.identity in seen:
            continue
        seen.add(check.identity)
        yield check
        if len(seen) >= 4:
            return
