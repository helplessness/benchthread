"""Domain-neutral observation checks. Source matching is not a support verdict."""
from __future__ import annotations

from decimal import Decimal, DecimalException
import json
import math
import re
import unicodedata

from . import provenance

SCHEMA = "tcode.measurement/v1"
NUMBER = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
EXPONENT = r"(?:\s*[×x]\s*10\s*\^?\s*([+-]?\d{1,3}))?"
VALUE = re.compile(rf"({NUMBER})(?:\s*±\s*({NUMBER}))?{EXPONENT}")
OCCURRENCE = re.compile(rf"(?<![a-zA-Z0-9_.+/-])({NUMBER})(?:\s*±\s*({NUMBER}))?{EXPONENT}(?!\d)")
# Match a quantitative phrase rather than enumerating the units of one discipline.
QUANTITY = re.compile(
    rf"(?<![A-Za-z0-9_.]){NUMBER}{EXPONENT}\s*(?:%|‰|°|[倍度克米秒伏瓦帕焦]|"
    r"(?:[a-zA-ZμΩÅµ]{1,6}(?=[/·⋅^⁻])|[A-Za-zμΩÅµ]{0,4}[A-ZμΩÅµ][A-Za-z]{0,3}(?![A-Za-z])|"
    r"(?!(?:and|or|in|as|on|at|to|of|the|is|by|was|has|for|are|but|can|not|a|an|we|it|et)\b)[a-z]{1,3}(?![A-Za-z])))"
)
SUPER = re.compile(r"[⁺⁻⁰¹²³⁴⁵⁶⁷⁸⁹]+")


def text(raw):
    # NFKC alone changes 10³ to 103, and 10⁻³ to 10−3.
    value = SUPER.sub(lambda m: "^" + unicodedata.normalize("NFKC", m[0]), str("" if raw is None else raw))
    value = provenance.normalize(value).replace("−", "-").replace("+−", "±").replace("+-", "±")
    # Some PDF fonts encode the degree sign as a white bullet.
    return re.sub(r"◦(?=\s*[CF]\b)", "°", value)


def unit_key(unit):
    # Preserve case, multiplication and exponents. "m s" and "ms" differ.
    value = re.sub(r"\s*([·⋅*/])\s*", r"\1", text(unit))
    value = re.sub(r"(?<=[a-zA-ZμΩ])\s+(?=[a-zA-ZμΩ])", "·", value)
    return re.sub(r"\s+|\^(?=[+-]\d)", "", value.replace("⋅", "·").replace("*", "·"))


def parse_number(raw, error=""):
    value = text(raw)
    if len(value) > 100:
        return None
    match = VALUE.fullmatch(value)
    if not match:
        return None
    try:
        power = int(match[3] or 0)
        number = Decimal(match[1])
        if power:
            number = number.scaleb(power)
        if not math.isfinite(float(number)) or (number and not float(number)):
            return None
        uncertainty = text(error)
        if len(uncertainty) > 100:
            return None
        if match[2]:
            printed = Decimal(match[2]).scaleb(power)
            if uncertainty and Decimal(uncertainty) != printed:
                return None  # never overwrite a printed uncertainty with a conflicting one
            uncertainty = str(printed)
        if uncertainty:
            if not re.fullmatch(NUMBER, uncertainty):
                return None
            err = Decimal(uncertainty)
            if err < 0 or not math.isfinite(float(err)) or (err and not float(err)):
                return None
        return (str(number) if power else match[1]), uncertainty
    except (DecimalException, ValueError, OverflowError):
        return None


def _observed(quote, value, error=""):
    """Look for a complete numeric token, never part of an ID, exponent or error."""
    value = Decimal(str(value))
    for match in OCCURRENCE.finditer(text(quote)):
        prefix = match.string[:match.start()].rstrip()
        if (prefix.endswith(("±", "^", "×", ">", "<", "≥", "≤"))
                or re.search(r"\d\s*[-–]$", prefix) or re.search(r"\d\s*[×x]\s*10$", prefix)):
            continue
        if re.match(r"(?:,\d|\s*[-–]\s*\d|\s*[×x]\s*10)", match.string[match.end():]):
            continue
        try:
            if Decimal(match[1]).scaleb(int(match[3] or 0)) != value:
                continue
            if bool(text(error)) != bool(match[2]):
                continue
            if match[2] and Decimal(match[2]).scaleb(int(match[3] or 0)) != Decimal(text(error)):
                continue
        except (DecimalException, ValueError, OverflowError):
            continue
        yield match


def _unit_in(unit, raw):
    if not unit:
        return True
    target = unit_key(unit)
    return any(unit_key(part) == target for part in re.split(r"[\[\]()|,;:]", text(raw))) or bool(
        re.search(r"(?<![a-zA-ZμΩ/·*^])" + re.escape(target) + r"(?![a-zA-ZμΩ0-9/·*^-])", text(raw)))


def _follows(match, unit):
    if not unit:
        return True
    suffix = match.string[match.end():].lstrip()
    if text(unit) == "fold":
        suffix = re.sub(r"^[-‐‑]\s*(?=fold\b)", "", suffix)
    pattern = re.escape(text(unit)).replace(r"\ ", r"\s+")
    return bool(re.match(pattern + r"(?![a-zA-ZμΩ0-9/·*^-]|\s*[/·*^])", suffix))


def mentions(label, line):
    label = text(label).casefold()
    return bool(label and re.search(r"(?<![a-z0-9_-])" + re.escape(label) + r"(?![a-z0-9_-])",
                                    text(line).casefold()))


def _condition_mismatch(condition, source):
    # Compare numeric qualifiers together with unit-like suffixes when present.
    context = text(source)
    for match in re.finditer(NUMBER, text(condition)):
        suffix = match.string[match.end():].lstrip()
        symbol = re.match(r"(?:°\s*[A-Za-z]|[%‰]|[a-zA-ZμΩ]{1,5}(?![a-zA-Z]))", suffix)
        token = re.escape(match[0])
        if symbol:
            token += r"\s*" + re.escape(symbol[0]) + r"(?![a-zA-ZμΩ0-9/·*^-])"
        if not re.search(r"(?<![\d.+-])" + token + r"(?!\d|\.\d)", context):
            return True
    return False


def verify(scope, chunk, location):
    """Check the independent source, not just the model's own quote."""
    metric = scope["metrics"][0]
    quote = scope["source_quote"]
    if not location.get("quote_match") or not text(quote) or text(quote) not in text(chunk.get("text")):
        return "引文与原文片段不符"
    value = scope["measurement"].get("raw_value", metric["value"])
    parsed = parse_number(value, scope["measurement"].get("error"))
    if not parsed or float(parsed[0]) != metric["value"]:
        return "原始数值与记录不符"
    unit = metric.get("unit") or ""
    error = parsed[1]
    if chunk.get("table_id") or chunk.get("kind") == "table_chunk":
        from .table_reading import check_table

        return check_table(scope, chunk, location)
    hits = list(_observed(quote, parsed[0], error))
    if not hits:
        return "未在原文引句中核对到该数值或误差"
    matching = [m for m in hits if _follows(m, unit)]
    named = mentions(metric["metric"], quote)
    if not matching:
        # Lists and flattened tables often give a unit only once. An
        # unconfirmed link is not a finding that the recorded unit is wrong.
        note = ("引文含该单位，未确认它与此读数的对应关系" if _unit_in(unit, quote)
                else "引文中未找到对应单位")
        return note if named else note + "；请同时核对指标名"
    if not named:
        return "引文中未匹配到指标名，请核对原文用词"
    if unit and sum(_follows(m, unit) for m in OCCURRENCE.finditer(text(quote))) != 1:
        return "引文包含多个同单位数值，请缩短到一个测量结果"
    context = quote
    if _condition_mismatch(scope.get("conditions"), context):
        return "未能从引文核实条件中的数值或单位"
    return ""


def identity(scope):
    """Conservative identity: only copies of the same observation may collapse."""
    metrics = scope.get("metrics") or []
    observation = scope.get("measurement") or {}
    if (not isinstance(metrics, list) or len(metrics) != 1 or not isinstance(metrics[0], dict)
            or not isinstance(observation, dict)):
        return ("import", json.dumps(scope, ensure_ascii=False, sort_keys=True, default=str))
    metric = metrics[0]
    unit = text(metric.get("unit"))
    scale = re.match(r"^(?:[×x]\s*)?10\s*\^?\s*([-+]\d{1,3})\s*", unit)
    if scale:
        unit = unit[scale.end():]
    raw = observation.get("raw_value", metric.get("value"))
    try:
        value = Decimal(str(raw))
        if scale:
            value = value.scaleb(int(scale[1]))
        if not value.is_finite():
            value = str(raw)
    except (DecimalException, ValueError, OverflowError):
        value = str(raw)
    name = text(metric.get("metric"))
    # Preserve the documented aliases only for legacy records.
    if not scope.get("source_doc_id"):
        name = {"Kiu": "Kiuc"}.get(name, name)
    anchors = scope.get("provenance")
    anchor = anchors[0] if isinstance(anchors, list) and anchors and isinstance(anchors[0], dict) else {}
    fields = (scope.get("source_doc_id"), scope.get("source_chunk_id"), anchor.get("page"), anchor.get("table_id"),
              anchor.get("row_index"), anchor.get("column_index"), scope.get("entity_type"),
              scope.get("entity_name") or observation.get("entity"), name, value, unit_key(unit),
              observation.get("participant"), observation.get("error"), observation.get("error_type"),
              scope.get("conditions") or observation.get("notes"),
              scope.get("source_quote") if not anchor.get("column_index") else None,
              scope.get("verification_issue"))
    return tuple(json.dumps(x, sort_keys=True, default=str) if isinstance(x, (list, dict)) else x for x in fields)


def observation(scope):
    """An observation belongs to its source before it belongs to any Wiki type."""
    return identity({**scope, "entity_type": None})


def already_reviewed(db, workdir, operations):
    """Do not request the same decision after a re-extract of unchanged evidence."""
    incoming = [c for op in operations if isinstance(op, dict) and isinstance(op.get("page"), dict)
                for c in op["page"].get("claims") or [] if isinstance(c, dict)
                and c.get("origin") == "configured_entity_extraction" and c.get("claim_id")
                and (c.get("scope") or {}).get("schema") == SCHEMA]
    ids = {eid for c in incoming for eid in c.get("evidence_ids") or []}
    if not ids:
        return set()
    rows = db.execute(
        "SELECT c.claim_id,c.scope_json,e.evidence_id,e.source_version "
        "FROM claim_evidence e JOIN claims c ON e.claim_id=c.claim_id JOIN pages p ON p.page_id=c.page_id "
        "WHERE e.evidence_id IN (SELECT value FROM json_each(?)) AND p.status='canonical' "
        "AND c.origin='configured_entity_extraction' AND json_extract(c.scope_json,'$.schema')=? "
        "AND json_extract(c.scope_json,'$.reviewed_edit') IS NOT NULL",
        (json.dumps(sorted(ids)), SCHEMA),
    ).fetchall()
    if not rows:
        return set()
    versions = provenance.snapshot(workdir, {r["evidence_id"] for r in rows})
    published = set()
    originals = set()
    for row in rows:
        eid = row["evidence_id"]
        if row["source_version"] and versions.get(eid) == row["source_version"]:
            scope = json.loads(row["scope_json"])
            published.add((eid, observation(scope)))
            originals.add((eid, row["claim_id"]))
    return {c["claim_id"] for c in incoming for eid in c.get("evidence_ids") or []
            if len(c["evidence_ids"]) == 1 and (
                (eid, c["claim_id"]) in originals or (eid, observation(c["scope"])) in published)}


def current_issue(claim, records, *, anchors=None):
    """A live check, not approval. Never silently clear a stored objection."""
    scope = claim.get("scope") or {}
    if scope.get("verification_issue"):
        return str(scope["verification_issue"])
    if scope.get("schema") != SCHEMA or claim.get("origin") != "configured_entity_extraction":
        return ""
    ids = claim.get("evidence_ids") or []
    if provenance.review_problem(claim, records, None):
        return ""  # source problems have their own, higher priority queue
    return source_issue(scope, records, ids, anchors=anchors)


def source_issue(scope, records, ids, *, anchors=None):
    """Recheck the live source at publication, including older pending proposals."""
    if len(ids) != 1 or ids[0] not in records:
        return "测量原文证据不唯一或不可用"
    record = records[ids[0]]
    chunk = record.metadata.get("paper_chunk") or {}
    if (not chunk or chunk.get("chunk_id") != scope.get("source_chunk_id")
            or not scope.get("source_quote") or len(scope.get("metrics") or []) != 1
            or not isinstance(scope.get("measurement"), dict)):
        return "缺少测量原文位置或结构化数据，请重新抽取"
    try:
        return verify(scope, chunk, anchors[0] if anchors else provenance.locate_chunk(scope, chunk))
    except (ValueError, KeyError, TypeError, AttributeError, IndexError, OverflowError):
        return "无法核对历史记录的数值格式"


def review_warnings(claims):
    scopes = [claim["scope"] for claim in claims if (claim.get("scope") or {}).get("schema") == SCHEMA]
    pending = sum(bool(s.get("attribution_pending") and not s.get("verification_issue")) for s in scopes)
    verify_count = sum(bool(s.get("verification_issue")) for s in scopes)
    warnings = []
    if verify_count:
        suffix = "，核实后仍需处理待归属记录" if any(
            s.get("verification_issue") and s.get("attribution_pending") for s in scopes) else ""
        warnings.append(f"{verify_count} 条实验测量待核实，请对照原文确认数值、条件和单位{suffix}。")
    if pending:
        warnings.append(f"{pending} 条实验测量待归属，已暂存在论文提案中。")
    return warnings


def blocked(scope):
    return scope.get("schema") == SCHEMA and (scope.get("verification_issue") or scope.get("attribution_pending"))
