"""Read an observation from an aligned table. No discipline-specific aliases."""
from __future__ import annotations

from decimal import Decimal, DecimalException
import re

from . import measurements as m

_SCALE = r"(?:[×x]\s*10\s*(?:(?:\^\s*)|(?=[+-]))([+-]?\d{1,3})(?![.\d]))"
_TITLE_SCALE = re.compile(r"(?<![\d.])(?:[×x]\s*)?10\s*(?:\^\s*|(?=[+-]))([+-]?\d{1,3})(?![.\d])")
_PAIR = rf"({m.NUMBER})(?:\s*±\s*({m.NUMBER}))?"
_SCALED = re.compile(rf"(?:\(({_PAIR})\)|({_PAIR}))\s*{_SCALE}")
_POINT = re.compile(_PAIR)
_UNIT_SCALE = re.compile(rf"^(?:[×x]\s*)?10\s*(?:\^\s*([+-]?\d{{1,3}})|([+-]\d{{1,3}}))\s*")


def split_unit(raw):
    unit = m.text(raw)
    match = _UNIT_SCALE.match(unit)
    if not match:
        return 0, unit
    return int(match[1] or match[2]), unit[match.end():].strip()


def _pair(raw):
    """Read only a complete nominal value, uncertainty and optional exponent."""
    match = _SCALED.fullmatch(raw)
    if match:
        return match[2] or match[5], match[3] or match[6], int(match[7])
    match = _POINT.fullmatch(raw)
    if match:
        return match[1], match[2], 0
    return None


def _parts(cell, unit):
    raw = m.text(cell)
    if unit and raw.endswith(unit):
        raw = raw[:-len(unit)].rstrip()
    point = _pair(raw)
    if point:
        return [(point, "single")]
    # Parentheses with a trailing multiplier are handled above. Never read an
    # exponent, uncertainty, range end or incomplete bracket as a second value.
    match = re.fullmatch(r"(.+?)\s+\(([^()]+)\)", raw)
    if match and (outer := _pair(match[1])) and (inner := _pair(match[2])):
        return [(outer, "primary"), (inner, "parenthetical")]
    return []


def _decimal(v, scale):
    number = Decimal(str(v))
    if not number.is_finite() or len(number.as_tuple().digits) > 28:
        raise ValueError("unsupported precision")
    return number.scaleb(scale)


def candidates(row, headers, scope):
    """Match the cell before inferring a subject. Ambiguities stay unresolved."""
    metric = scope["metrics"][0]
    obs = scope.get("measurement") or {}
    if not isinstance(obs, dict):
        return []
    power, unit = split_unit(metric.get("unit"))
    parsed = m.parse_number(obs.get("raw_value", metric.get("value")), obs.get("error"))
    if not parsed:
        return []
    amount, error = parsed
    found = []
    for i in range(1, len(row)):
        for (number, uncertainty, exponent), part in _parts(row[i], unit):
            try:
                # A multiplier printed in a row / column heading is implicit in
                # each cell and may not be applied a second time.
                scales = {int(hit[1]) for t in (headers[i], row[0]) for hit in _TITLE_SCALE.finditer(m.text(t))}
                if scales:
                    if scales != {power} or exponent:
                        continue
                    exponent = power
                if _decimal(number, exponent) != _decimal(amount, power):
                    continue
                if error and (not uncertainty or _decimal(uncertainty, exponent) != _decimal(error, power)):
                    continue
            except (DecimalException, ValueError, TypeError):
                continue
            found.append((i, part, bool(uncertainty)))
    # If the columns identify objects, a matching number in another object's
    # column must never win, even if that number appears only once.
    label = scope.get("entity_name")
    for term in (label, metric.get("metric")):
        eligible = [i for i, h in enumerate(headers) if i and m.mentions(term, h)]
        if eligible and not m.mentions(term, row[0]):
            found = [hit for hit in found if hit[0] in eligible]
    return found


def matches(cell, amount):
    try:
        point = _pair(m.text(cell))
        return bool(point and _decimal(point[0], point[2]) == _decimal(amount, 0))
    except (DecimalException, ValueError, TypeError):
        return False


def context_for(chunk, location):
    """Bind a qualified value to the appropriate statement, not the whole table."""
    caption = str(chunk.get("caption") or "")
    notes = " ".join(str(n) for n in (chunk.get("footnotes") or []))
    footer = str(chunk.get("text") or "").partition("Footnotes:")[2]
    lines = [x for part in (caption, notes or footer) for x in re.split(r"(?<=[。；;])|\.\s+|\n", part) if x]
    if location.get("value_part") in {"parenthetical", "primary"}:
        parenthetical = re.compile(r"parenthes|in brackets|括号|括弧", re.I)
        return " ".join(x for x in lines if bool(parenthetical.search(x)) ==
                        (location["value_part"] == "parenthetical"))
    return caption


def check_table(scope, chunk, location):
    metric = scope["metrics"][0]
    if location.get("issue") or not location.get("column_index"):
        return "原表行列或数值无法唯一定位"
    header, cell, row = location["header"], location["cell"], location["row"]
    if not m.mentions(metric["metric"], header) and not m.mentions(metric["metric"], row[0]):
        return "原表行列标题未匹配到指标名，请核对原表用词"
    power, unit = split_unit(metric.get("unit"))
    if unit and not any(m._unit_in(unit, item) for item in (header, row[0], cell)):
        return "请核对原表单位及倍率"
    if any(_TITLE_SCALE.search(m.text(h)) for h in (header, row[0])) and not power:
        return "请保留原表标题中的数量级"
    obs = scope["measurement"]
    parsed = m.parse_number(obs.get("raw_value", metric.get("value")), obs.get("error"))
    if not parsed or bool(parsed[1]) != bool(location.get("has_uncertainty")):
        return "数值或误差与单元格不符"

    conditions = scope.get("conditions")
    if location.get("value_part") in {"primary", "parenthetical"}:
        context = context_for(chunk, location)
        if not context or not re.search(r"\d", m.text(conditions)) or m._condition_mismatch(conditions, context):
            return "括号内外的测量条件需要核对表注"
    elif m._condition_mismatch(conditions, " | ".join([*(v for i, v in enumerate(row, 1)
                                                      if i != location["column_index"]), header,
                                                      context_for(chunk, location)])):
        return "未能从该行、表头或表注核实条件中的数值或单位"
    return ""
