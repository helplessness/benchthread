"""Find distinct, testable questions. A comparison cannot schedule an experiment."""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from itertools import combinations

from . import discovery_match, provenance
from . import history_science as science
from .autonomy import Blocked
from .decision_schema import SCOPE_WHERE
from .decision_store import digest, insert
from .history_index import CHECKS, SOURCES
from .history_sources import (
    Reader,
    Source,
    intent_topic,
    normalize,
    subject_head,
    terms,
    topic,
)
from .models import canonical_json

_DAY = 86400
_RULES = {"contrast", "measured", "recount", "analogy", "composition"}
_ANGLES = (
    (
        "composition",
        r"分[层组]|来源|样本构成|占比|组成|子集|strat(?:a|ify)|sample mix|population|subset|group",
    ),
    ("instrument", r"设备|仪器|传感器|相机|平台版本|device|instrument|camera|sensor"),
    ("batch", r"批次|批号|批间|batch|lot\b"),
    ("time", r"时段|时间窗|日期|季节|周期|延时|duration|window|season"),
    ("method", r"方法|口径|标签版本|校准|阈值|预处理|threshold|calibrat|protocol|preprocess"),
)
_CONTEXT = ("intent", "constraint", "hypothesis", "counter", "failure", "known")
_OBSERVED = ("report", "measurement", "observation")
_DENY = {
    "unit",
    "method",
    "condition",
    "scope",
    "label",
    "baseline",
    "different_control",
    "unverified_subject",
}


def axes(text):
    # Naming one column twice does not provide an independent prediction.
    if re.search(
        r"(?:设备|仪器)(?:就是|即|等同于|又称|也叫|=)(?:样本)?来源|"
        r"(?:样本)?来源(?:就是|即|等同于|又称|也叫|=)(?:设备|仪器)",
        text,
    ):
        text = re.sub("设备|仪器", "", text)
    return [key for key, pattern in _ANGLES if re.search(pattern, text, re.IGNORECASE)]


def closure_tag(axis):
    return "closed:" + digest(axis)[:18]


def overlaps(text, other):
    left, right = set(axes(text)), set(axes(other))
    if left and right and left.isdisjoint(right):
        return False
    a, b = terms(text), terms(other)
    if not a or not b:
        return False
    if normalize(text) == normalize(other) or (len(a & b) >= 3 and len(a & b) / min(len(a), len(b)) >= 0.65):
        return True
    return bool(set(axes(text)) & set(axes(other)) and topic(text) == topic(other))


def _related(a, b):
    if a.essence == b.essence or (a.root and a.root == b.root):
        return False
    labels = {a.role, b.role}
    if not labels.intersection(_OBSERVED + ("failure", "constraint")):
        return False
    left = a.group or topic(a.text, a.record.get("metric"))
    right = b.group or topic(b.text, b.record.get("metric"))
    if left and left == right:
        return True
    common = terms(a.text + " " + a.subject) & terms(b.text + " " + b.subject)
    if "intent" in labels:
        # Two isolated bigrams (e.g. a place and a generic noun) are weak evidence.
        return any(len(term) >= 3 for term in common) or len(common) >= 3
    return len(common) >= 2 or any(len(term) >= 4 for term in common)


def _supported_intent(intent, a, b, context, allowed):
    """Bridge a paraphrased decision only with independent, model-visible corroboration."""
    if (
        intent.role != "intent"
        or not science.stakes(intent.text)
        or a.role not in _OBSERVED
        or b.role not in _OBSERVED
        or any(src.domain not in allowed or src.derived for src in (intent, a, b))
    ):
        return False
    name, subject = subject_head(intent.text), subject_head(a.text)
    if (
        not name
        or not subject
        or subject != subject_head(b.text)
        or name[:2] != subject[:2]
    ):
        return False
    if not set(name[2:]).intersection(subject[2:]):
        return False
    return any(
        x.role == "constraint"
        and x.domain in allowed
        and not x.derived
        and subject_head(x.text) == subject
        for x in context
    )


def _purpose_key(items, purpose, *, ordered=False):
    roots = [(s.root or s.essence, s.essence) for s in items]
    # Titles, row numbers, prompt, model and grant versions cannot buy another check.
    stable = roots if ordered else sorted(roots)
    return digest([purpose, stable]), digest(sorted({a for a, _ in roots}))


@dataclass(frozen=True)
class Check:
    purpose: str
    selected: tuple[Source, ...]
    core: int = 2
    ordered: bool = False
    proposal: dict | None = None
    relation: str = ""
    prior: str = ""

    @property
    def identity(self):
        return _purpose_key(self.selected[: self.core], self.purpose, ordered=self.ordered)


def _known(sources, card, aim, selected):
    text = card["question"] if card else " ".join(s.text for s in selected)
    for src in sources:
        if src.role != "known":
            continue
        named = axes(src.text)
        same = topic(src.text) == topic(text)
        if overlaps(src.text, text) or (aim in named and same):
            return True
        # A user may describe both outcomes without naming our proposed
        # axis. Require distinctive terms from each, not just the metric.
        if not card and same and not named and src.domain == "chat":
            left, right = (terms(x.text) for x in selected[:2])
            actual = terms(src.text)
            if (left - right) & actual and (right - left) & actual and len(actual & left & right) >= 3:
                return True
    return False


def _context_order(src):
    return not src.critical, not science.stakes(src.text), src.role == "hypothesis", src.essence


def _directions(sources, allowed):
    from .followups import enabled
    from .history_reasoning import evidential
    from .history_reasoning import gap as design_gap

    if enabled(14):
        sources = [s for s in sources if evidential(s)]
    unique, seen = [], set()
    for s in sources:
        root = s.root or s.essence
        if root in seen or s.essence in seen:
            continue
        seen.update((root, s.essence))
        unique.append(s)
    observed = [s for s in unique if s.role in _OBSERVED]
    context = [s for s in unique if s.role in _CONTEXT and not s.derived]
    # Facts and constraints outrank background guesses. Random record IDs
    # cannot change reference order when the evidence is identical.
    context.sort(key=_context_order)
    entries = science.with_details(sorted(observed, key=lambda x: x.observed_at or x.locator.get("time", "")))
    attempts = set()
    gaps = set()
    # A context document must not indirectly unlock a comparison that
    # failed on its primary measurements (e.g. incompatible label schemes).
    blocked_observations = set()
    for a, b in combinations(entries + context, 2):
        if not _related(a, b):
            continue
        if a.role not in _OBSERVED and b.role in _OBSERVED:
            a, b = b, a
        if a.role in ("intent", "hypothesis") or b.role in ("intent", "hypothesis"):
            continue
        if a.role == "failure" and b.role == "failure":
            continue
        relevant = [
            s for s in context if s not in (a, b) and (_related(s, a) or _related(s, b))
        ]
        # Measured exceptions must also be present when they are not one
        # of the two initial records. Derived notes cannot become measurements.
        extra = [
            x
            for x in entries
            if x not in (a, b) and x.critical and (_related(x, a) or _related(x, b))
        ]
        relevant = extra + relevant
        if sum(x.critical for x in relevant) > 6 or any(
            x.record.get("counter_missing") for x in (a, b, *relevant)
        ):
            if "counter_missing" not in gaps:
                gaps.add("counter_missing")
                yield Check("comparability", (a, b), prior="counter_missing")
            continue
        selected = (a, b, *relevant[:6])
        # A weak bridge may use only an original that will actually be in
        # this request. Never push out a counterexample or other evidence.
        if len(selected) < 8 and not any(
            s.role == "intent" and science.stakes(s.text) for s in selected
        ):
            linked = next(
                (
                    s
                    for s in context
                    if _supported_intent(s, a, b, selected[2:], allowed)
                ),
                None,
            )
            if linked:
                selected = (a, b, *sorted((*selected[2:], linked), key=_context_order))
        if not science.worthwhile(selected):
            continue
        if b.role not in _OBSERVED and a.ident in blocked_observations:
            continue
        gap = science.incompatible(a, b)
        missing = design_gap(selected)
        if not gap and missing == "incomparable":
            gap = missing
        if gap:
            if a.role in _OBSERVED and b.role in _OBSERVED:
                blocked_observations.update((a.ident, b.ident))
            if gap not in gaps:
                gaps.add(gap)
                yield Check("comparability", selected, prior=gap)
            continue
        local = None
        kind = ""
        relation = ""
        if a.record.get("metric") and b.record.get("domain"):
            first, second = science.comparison_records(a, b)
            kind, why = discovery_match._check(first, second, terms(a.subject + " " + a.text))
            if why in _DENY or why in ("copy", "unrelated"):
                if why in _DENY and why not in gaps:
                    gaps.add(why)
                    yield Check("comparability", selected, prior=why)
                continue
            if kind:
                offer = discovery_match._proposal(kind, first, second)
                relation = offer["signature"]
                local = science.rule_card(offer, selected[:2])
        if not local and a.role in _OBSERVED and b.role in _OBSERVED:
            local = science.grouped(selected)
            if local:
                kind = "composition"
        if local:
            key = kind, a.essence, b.essence
            if key not in attempts:
                attempts.add(key)
                attempts.add(kind)
                yield Check(
                    kind,
                    selected,
                    ordered=kind == "composition",
                    proposal=local,
                    relation=relation,
                    prior="known" if _known(sources, local, kind, selected) else "",
                )
            if kind != "composition":
                continue
        if a.domain not in allowed or b.domain not in allowed:
            continue
        # Select again after removing local-only sources. No local-only fragment,
        # derived value, vocabulary or search term becomes a prompt parameter.
        submitted = tuple(x for x in selected if x.domain in allowed and not x.derived)
        if any(x.critical and x not in submitted for x in selected):
            continue
        text = " ".join(s.text for s in submitted)
        decision = any(science.stakes(s.text) for s in submitted)
        if not decision and not (
            any(x.role in _OBSERVED for x in submitted) and any(x.role == "failure" for x in submitted)
        ):
            continue
        if not any(s.role in _OBSERVED + ("failure",) for s in submitted):
            continue
        if submitted != selected:
            missing = design_gap(submitted)
        if missing:
            if missing not in gaps:
                gaps.add(missing)
                yield Check("comparability",submitted,prior=missing)
            continue
        if any(s.role == "failure" for s in submitted) and not any(
            s.role in ("constraint", "measurement", "observation", "report") for s in submitted
        ):
            continue
        # A single reading and a generic goal are never a new comparison.
        if sum(x.role in _OBSERVED for x in submitted) == 1 and not any(
            x.role in ("constraint", "failure", "counter") for x in submitted
        ):
            continue
        possible = axes(text)
        if (
            b.role == "constraint"
            and science._counts(a)
            and possible == ["composition"]
            and not any(x.critical for x in submitted)
        ):
            # A glossary of the same grouping fields cannot substitute
            # for the missing second observation.
            continue
        if not possible:
            if (
                a.role in _OBSERVED
                and b.role in _OBSERVED
                and re.search(r"\d+\s*/\s*\d+", a.text)
                and re.search(r"\d+\s*/\s*\d+", b.text)
                and not any(x.role in ("failure", "constraint", "counter") for x in submitted)
            ):
                # Two totals alone do not establish a distinguishable comparison.
                continue
            possible = ["condition" if "failure" in {x.role for x in submitted} else "open"]
        for purpose in possible:
            if purpose == kind or purpose in attempts:
                continue
            attempts.add(purpose)
            yield Check(purpose, submitted, prior="known" if _known(sources, None, purpose, selected) else "")
        if len(attempts) >= 8:
            break


def _neighbours(reader, key, domains=None):
    """Small, stratified sample. Reserve places for old failures and counter evidence."""
    db, s = reader.db, reader.s
    rows = {}
    from .history_sources import DOMAIN
    kinds = [k for k,d in DOMAIN.items() if d in domains] if domains is not None else []
    restricted = " AND kind IN (" + ",".join("?" * len(kinds)) + ")" if domains is not None else ""

    def add(query, params):
        for row in db.execute(
            f"SELECT source_id,locator,tags,role FROM {SOURCES} WHERE {SCOPE_WHERE} "
            f"AND status='active'{restricted} AND {query}",
            (*s.scope, *kinds, *params),
        ):
            rows[row[0]] = row

    for role in (*_OBSERVED, *_CONTEXT):
        if role == "known":
            before = len(rows)
            add("topic=? AND role=? ORDER BY sequence DESC LIMIT 12", (key, role))
            # A busy topic can have many resolved but unrelated questions.
            # Keep one live reference per comparison axis even when older than
            # the recent sample. Only the bounded set of originals is opened.
            if len(rows) - before == 12:
                for axis, _ in _ANGLES:
                    add(
                        "topic=? AND role=? AND instr(tags,?)>0 ORDER BY sequence DESC LIMIT 1",
                        (key, role, closure_tag(axis)),
                    )
            continue
        if role in _OBSERVED:
            add(
                "topic=? AND role=? AND json_extract(tags,'$[0]')='counter' ORDER BY sequence LIMIT 9",
                (key, role),
            )
            add(
                "topic=? AND role=? AND json_extract(tags,'$[0]')='strata' ORDER BY sequence DESC LIMIT 4",
                (key, role),
            )
        if role in _CONTEXT:
            if role in ("failure", "counter"):
                # One more than a full prompt makes overflow observable. Do
                # not silently choose convenient evidence from a long tail.
                add("topic=? AND role=? ORDER BY sequence LIMIT 9", (key, role))
            add(
                "topic=? AND role=? AND json_extract(tags,'$[0]')='priority' ORDER BY sequence DESC LIMIT 2",
                (key, role),
            )
        add("topic=? AND role=? ORDER BY sequence LIMIT 2", (key, role))
        add("topic=? AND role=? ORDER BY sequence DESC LIMIT 1", (key, role))
    tags, subjects = set(), set()
    for row in rows.values():
        keys = json.loads(row["tags"])
        if row["role"] in _OBSERVED:
            subjects.update(t for t in keys if t.startswith("subject:"))
        tags.update(
            t
            for t in keys
            if not t.startswith("closed:")
            and t not in ("priority", "strata", "counter")
        )
    # Reuse idx_history_priority instead of extending the global recency
    # window. These are candidates only: _directions checks the originals.
    for hint in sorted(subjects)[:8]:
        add(
            "topic=? AND role='intent' AND json_extract(tags,'$[0]')='priority' ORDER BY sequence DESC LIMIT 2",
            (intent_topic(hint),),
        )
    # Compare only projected tags, never fetch other text by a global search.
    if tags:
        for role in _CONTEXT:
            matches = db.execute(
                f"SELECT source_id,locator,tags FROM {SOURCES} WHERE {SCOPE_WHERE} "
                f"AND status='active'{restricted} AND role=? ORDER BY sequence DESC LIMIT 16",
                (*s.scope, *kinds, role),
            )
            # Prefer a supported decision to an incidental, more recent mention.
            ranked = []
            for r in matches:
                if r[0] in rows:
                    continue
                candidate = json.loads(r[2])
                overlap = len(tags.intersection(candidate))
                if overlap:
                    ranked.append((("priority" in candidate, overlap), r))
            if ranked:
                best = max(ranked, key=lambda item: item[0])[1]
                rows[best[0]] = best
    result = []
    for row in rows.values():
        try:
            record = reader.read(json.loads(row[1]))
        except Blocked:
            raise
        except (LookupError, ValueError):
            continue
        if record and record.text:
            result.append(record)
    return result


def _scoped_directions(reader, key):
    from .history_reasoning import deeper, material_window

    group = _neighbours(reader, key)
    allowed = set(reader.h["model_sources"])
    if allowed != set(reader.h["sources"]):
        yield from _directions(group, ())
        if not allowed or any(v.critical and v.domain not in allowed for v in group):
            return
        # Rebuild the seed and every lookup from model-visible sources alone.
        permitted = _neighbours(reader, key, allowed)
        if not any(x.metadata()["topic"] == key for x in permitted):
            return
    else:
        permitted = group
    restricted = permitted is not group
    paired, expanded = material_window(reader, permitted, allowed)
    basic = list(_directions(paired, allowed))
    # An explicit definition or necessary counterexample should reach the
    # model before a generic request about the very same pair. A deterministic
    # calculation, known resolution or incompatibility always wins.
    families = {c.identity[1] for c in basic if c.proposal or c.prior}
    enriched = {}
    for check in deeper(reader, expanded, allowed):
        family = check.identity[1]
        if family not in families and not _known(group, None, check.purpose, check.selected):
            enriched.setdefault(family, check)
    for check in basic:
        if restricted and (check.proposal or check.purpose == "comparability"):
            continue
        family = check.identity[1]
        if family in enriched:
            if family not in families:
                yield enriched[family]
                families.add(family)
            continue
        yield check
    for family, check in enriched.items():
        if family not in families:
            yield check


def compare(reader: Reader, cursor, deadline, limit):
    checks = []
    groups = 0
    while groups < limit and len(checks) < limit and time.monotonic() < deadline:
        row = reader.db.execute(
            f"SELECT topic FROM {SOURCES} WHERE {SCOPE_WHERE} AND status='active' AND topic>? "
            "ORDER BY topic LIMIT 1",
            (*reader.s.scope, cursor.get("topic", "")),
        ).fetchone()
        if row is None:
            return checks, groups, True
        offset = cursor.get("offset", 0)
        for pos, check in enumerate(_scoped_directions(reader, row[0])):
            if pos < offset:
                continue
            if len(checks) >= limit:
                cursor["offset"] = pos
                return checks, groups, False
            checks.append(check)
        cursor.pop("offset", None)
        cursor["topic"] = row[0]
        groups += 1
    return checks, groups, False


def enqueue(db, s, check, now, h):
    ident, family = check.identity
    prior = check.prior
    refs = [i.ref() for i in check.selected]
    if check.relation and s.one(
        db,
        "research_discoveries",
        "json_extract(body,'$.signature')=?",
        check.relation,
        required=False,
        columns="finding_id",
    ):
        prior = "known"
    existing = s.one(db, CHECKS, "check_id=?", ident, required=False)
    coverage = canonical_json(
        {
            "verified": True,
            "local": bool(check.proposal),
            "relation": check.relation,
            "generation": h["generation"],
            "ordered": check.ordered,
            "rare": any(x.critical for x in check.selected),
        }
    )
    state = "done" if prior else "queued"
    encoded = canonical_json(refs)
    if existing:
        if existing["state"] not in ("waiting", "queued", "stale") or existing["request_id"]:
            return
        db.execute(
            f"UPDATE {CHECKS} SET refs=?,coverage=?,state=?,reason=?,due=?,updated=? "
            f"WHERE {SCOPE_WHERE} AND check_id=?",
            (encoded, coverage, state, prior, now, now, *s.scope, ident),
        )
        # Each revision and its typed edges were saved in one transaction.
        if existing["refs"] == encoded or s.one(
            db,
            "research_dependencies",
            "consumer_type='history_check' AND consumer_id=? AND consumer_version=? LIMIT 1",
            ident,
            digest(refs),
            required=False,
            columns="consumer_id",
        ):
            return
    else:
        insert(
            db,
            CHECKS,
            s.scope,
            check_id=ident,
            family=family,
            purpose=check.purpose,
            refs=encoded,
            coverage=coverage,
            state=state,
            reason=prior,
            due=now,
            request_id="",
            finding_id="",
            updated=now,
        )
    for ref in refs:
        provenance.edge(
            db,
            s,
            ("history_source", ref["id"], ref["version"]),
            ("history_check", ident, digest(refs)),
            "depends",
            "复盘核对",
        )


def local_result(row, sources):
    if row["purpose"] == "composition":
        card = science.grouped(sources)
        return science.with_counters(card, sources) if card else None
    a, b = sources[:2]
    first, second = science.comparison_records(a, b)
    kind, _ = discovery_match._check(first, second, terms(a.text + " " + a.subject))
    if not kind or kind != row["purpose"]:
        return
    card = science.rule_card(discovery_match._proposal(kind, first, second), sources[:2])
    if (first is not a.record or second is not b.record) and science.incompatible(a, b):
        return
    return science.with_counters(card, sources)
