"""Disposable, scope-local lookups. An index hit never supplies evidence."""

from __future__ import annotations

import json
import re

from .decision_schema import SCOPE_COLUMNS, SCOPE_WHERE
from .decision_store import digest
from .history_sources import DOMAIN, normalize, subject_head
from .schema import schema_version


def identity(source):
    if (
        source.role not in {"report", "measurement", "observation", "failure"}
        or source.derived
    ):
        return ""
    if source.subject:
        return digest(["object", normalize(source.subject)])
    if source.record.get("metric") and source.record.get("subject"):
        return digest(["metric", source.record["subject"], source.record["metric"]])
    return ""


_METHOD_FIELDS = (
    "原始对象编号",
    "原页编号",
    "馆藏号",
    "样本编号",
    "来源批次",
    "标签版本",
    "采样时段",
    "受试者编号",
    "批次编号",
    "批内对照",
    "独立复测",
)


def method_fields(text):
    return {field for field in _METHOD_FIELDS if field in text}


def comparison_term(source):
    """An exact totals fingerprint narrows a search. The raw strata still require verification."""
    from .history_science import _counts

    if not (key := identity(source)) or not (values := _counts(source)):
        return ""
    return digest(["strata/1", key, *values[:3]])


def opposition(term):
    return digest(["counter/1", term])


def keys(source):
    key = identity(source)
    result = [key] if key else []
    if key and source.critical:
        result.append(opposition(key))
    if key and (term := comparison_term(source)):
        result.append(term)
    from .followups import enabled

    if not enabled(14):
        return result if enabled() else []
    if source.derived and source.role != "known":
        return result
    # Do not expand routine chat or index numbers, paths and incidental words.
    if source.role == "intent":
        from .history_science import stakes

        if not stakes(source.text):
            return result
    head = subject_head(source.text)
    if head:
        result.append(_tag(head))
    # Long technical names and explicit object identifiers can be lookup seeds.
    # Short abbreviations are useful only alongside an actual definition.
    result.extend(_tag(m) for m in _TERMS.findall(source.text)[:5])
    if source.role == "method" or key:
        result.extend(_tag(field) for field in sorted(method_fields(source.text)))
    for key in (
        "metric",
        "subject",
        "scope",
        "label",
        "condition",
        "origin",
        "baseline",
    ):
        if source.record.get(key):
            result.append(digest([key, normalize(source.record[key])]))
    if source.role in {"constraint", "intent"}:
        for names in definitions(source.text):
            result.extend(_tag(name) for name in names)
    return list(dict.fromkeys(result))[:12]


_TERMS = re.compile(r"(?<![a-zA-Z0-9])([a-zA-Z][a-zA-Z0-9_-]{1,23})(?![a-zA-Z0-9])")
_NAME = r"[\u3400-\u9fff]{2,14}|[a-zA-Z][a-zA-Z0-9_-]{1,23}"
_DEFINITION = re.compile(
    rf"(?P<full>{_NAME})[”“\s]*(?:[（(]\s*(?:简称|缩写|又称|英文名)?|简称|亦称|又称|也叫|等同于|对应字段|即指|也称为|即为|=|\balso known as\b|\baka\b)"
    rf"[“\s]*(?P<short>{_NAME})",
    re.IGNORECASE,
)
_NEGATED = re.compile(
    r"不是|不再|不同|不等|并非|不得|禁止|不指|不能|未确定|可能|假设|是否|已失效|废弃|截至|截止|仅限|旧版|曾用|过期|\b(?:not|never|maybe|unless|deprecated|obsolete)\b",
    re.IGNORECASE,
)


def _tag(name):
    word = normalize(name)
    return digest(["name", word[:4] if re.match(r"[\u3400-\u9fff]", word) else word])


def definitions(text):
    for sentence in re.split(r"[。！？;；\n]", text):
        if _NEGATED.search(sentence):
            continue
        for match in _DEFINITION.finditer(sentence):
            a, b = (normalize(part) for part in match.groups())
            # Parenthesized counts and ordinary asides are not a glossary.
            if ("(" in match[0] or "（" in match[0]) and not re.search(
                r"简称|缩写|又称|英文名|[A-Z]{2}", match[0]
            ):
                continue
            if a != b and (len(a) >= 4 or len(b) >= 4) and not b.isnumeric():
                yield a, b


def unchanged(db, store, rows):
    """Diff one refreshed page using exact metadata and retained authorized relation keys."""
    if not rows or schema_version(db) < 31:
        return set()
    same = set()
    fields = (
        "kind",
        "locator",
        "fact_root",
        "source_version",
        "essence",
        "tags",
        "topic",
        "role",
    )
    slots = ",".join("?" * len(rows))
    params = (*store.scope, *rows)
    for before in db.execute(
        f"""SELECT source_id,{",".join(fields)} FROM research_history_sources
            WHERE {SCOPE_WHERE} AND source_id IN ({slots}) AND status='active'""",
        params,
    ):
        key = before["source_id"]
        if all(before[f] == rows[key][f] for f in fields):
            same.add(key)
    if same:
        keys = {k: set() for k in same}
        for key, term in db.execute(
            f"""SELECT source_id,term FROM research_history_terms
                WHERE {SCOPE_WHERE} AND source_id IN ({slots})""",
            params,
        ):
            if key in same:
                keys[key].add(term)
        same = {key for key in same if keys[key] == set(rows[key].get("links", ()))}
    return same


def update(db, store, rows):
    if not rows or schema_version(db) < 31:
        return
    db.executemany(
        f"DELETE FROM research_history_terms WHERE {SCOPE_WHERE} AND source_id=?",
        ((*store.scope, key) for key in rows),
    )
    db.executemany(
        f"""INSERT OR IGNORE INTO research_history_terms
        ({SCOPE_COLUMNS},term,source_id,domain,role,sequence)
        SELECT {SCOPE_COLUMNS},?,source_id,?,role,sequence FROM research_history_sources
        WHERE {SCOPE_WHERE} AND source_id=? AND status='active'""",
        (
            (term, DOMAIN[row["kind"]], *store.scope, key)
            for key, row in rows.items()
            for term in row.get("links", ())
        ),
    )


def retire(db, store, ids):
    if ids and schema_version(db) >= 31:
        db.executemany(
            f"DELETE FROM research_history_terms WHERE {SCOPE_WHERE} AND source_id=?",
            ((*store.scope, ident) for ident in ids),
        )


def related(reader, term, *, domains, limit=24):
    if not term or not domains:
        return []
    db, s = reader.db, reader.s
    slots = ",".join("?" * len(domains))
    rows = db.execute(
        f"""SELECT source_id FROM research_history_terms WHERE {SCOPE_WHERE}
        AND term=? AND domain IN ({slots}) ORDER BY sequence DESC LIMIT ?""",
        (*s.scope, term, *sorted(domains), limit),
    ).fetchall()
    result = []
    for (sid,) in rows:
        row = s.one(
            db, "research_history_sources", "source_id=? AND status='active'", sid
        )
        src = reader.read(json.loads(row["locator"]))
        if not src or src.version != row["source_version"] or src.ident != sid:
            raise LookupError("原件已变化")
        result.append((src, row["sequence"]))
    return result
