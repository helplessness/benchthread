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


_NOTE_MARKS = "*†‡§"


def _notes(chunk):
    notes = chunk.get("footnotes") or str(chunk.get("text") or "").partition("Footnotes:")[2]
    if isinstance(notes, list):
        notes = "\n".join(map(str, notes))
    return str(notes).splitlines()


def sample_label(label, chunk, location):
    """Strip a footnote only for entity lookup. Never alter the source cell or quote."""
    if not chunk.get("table_id") or not location.get("column_index") or location.get("issue"):
        return label
    suffix = re.search(rf"([{_NOTE_MARKS}]+)$", label)
    if not suffix:
        return label
    headings = (location["row"][0], location["header"])
    if not any(m.text(label).casefold() == m.text(h).casefold() for h in headings):
        return label
    if not any(re.match(rf"^\s*{re.escape(suffix[1])}(?![{_NOTE_MARKS}])\s*\S", line) for line in _notes(chunk)):
        return label
    return label[:suffix.start()].strip() or label


def _metric_matches(metric, heading, unit):
    if m.mentions(metric, heading):
        return True
    # Metric (unit)† and Metric† denote the same column. Never discard
    # the marker itself: adjacent columns may differ only by that marker.
    if not unit or not m.text(metric).endswith(tuple(_NOTE_MARKS)):
        return False
    compact = re.sub(
        rf"\s*\(([^()]+)\)\s*(?=[{_NOTE_MARKS}])",
        lambda match: "" if m.unit_key(match[1]) == m.unit_key(unit) else match[0],
        m.text(heading),
    )
    return m.mentions(re.sub(rf"\s+(?=[{_NOTE_MARKS}])", "", m.text(metric)), compact)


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
    for matches_term in (lambda h: m.mentions(label, h),
                         lambda h: _metric_matches(metric.get("metric"), h, unit)):
        eligible = [i for i, h in enumerate(headers) if i and matches_term(h)]
        if eligible and not matches_term(row[0]):
            found = [hit for hit in found if hit[0] in eligible]
    return found


def matches(cell, amount):
    try:
        point = _pair(m.text(cell))
        return bool(point and _decimal(point[0], point[2]) == _decimal(amount, 0))
    except (DecimalException, ValueError, TypeError):
        return False


def _caption_unit(caption, metric, unit, headings):
    """Only accept an explicit shared unit for this family of measurements."""
    if any(re.search(r"[\[(]", h) or _TITLE_SCALE.search(m.text(h)) for h in headings):
        return False
    declarations = re.findall(r"\b([A-Za-z][\w-]{1,20})\s*\(([^()]+)\)\s+values\b", m.text(caption))
    name = m.text(metric).rstrip(_NOTE_MARKS).strip()
    units = {m.unit_key(u) for symbol, u in declarations
             if re.fullmatch(re.escape(symbol) + r"(?:[A-Z0-9]\w*)?", name)}
    return units == {m.unit_key(unit)}


def _applicable_notes(chunk, location):
    marked = set()
    for heading in (location["header"], location["row"][0]):
        if tail := re.search(rf"([{_NOTE_MARKS}]+)\s*$", heading):
            marked.add(tail[1])
    include = True
    for line in _notes(chunk):
        if marker := re.match(rf"^\s*([{_NOTE_MARKS}]+)", line):
            include = marker[1] in marked
        if include:
            yield line


_PARENTHETICAL = re.compile(r"parenthes|in brackets|括号|括弧", re.I)


def context_for(chunk, location):
    """Bind a qualified value to the appropriate statement, not the whole table."""
    caption = str(chunk.get("caption") or "")
    notes = " ".join(_applicable_notes(chunk, location))
    part = location.get("value_part")
    lines = re.split(r"(?<=[。；;])|\.\s+|\n", caption + "\n" + notes)
    return " ".join(x for x in lines if bool(_PARENTHETICAL.search(x)) == (part == "parenthetical"))


def check_table(scope, chunk, location):
    metric = scope["metrics"][0]
    if location.get("issue") or not location.get("column_index"):
        return "原表行列或数值无法唯一定位"
    header, cell, row = location["header"], location["cell"], location["row"]
    power, unit = split_unit(metric.get("unit"))
    if not any(_metric_matches(metric["metric"], heading, unit) for heading in (header, row[0])):
        return "原表行列标题未匹配到指标名，请核对原表用词"
    if (unit and not any(m._unit_in(unit, item) for item in (header, row[0], cell))
            and not _caption_unit(chunk.get("caption"), metric["metric"], unit, (header, row[0]))):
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
        # The enclosing condition must be identified independently from a
        # shared note; a matched footnote alone cannot distinguish two values.
        common = " ".join(line for line in _applicable_notes(chunk, location)
                          if not _PARENTHETICAL.search(line))
        if (not context or not any(m._condition_mismatch(x[0], common) and not m._condition_mismatch(x[0], context)
                                   for x in re.finditer(m.NUMBER, m.text(conditions)))
                or m._condition_mismatch(conditions, context + " " + common)):
            return "括号内外的测量条件需要核对表注"
    else:
        # Preserve dedicated condition columns (e.g. 300 K), but do not
        # accept a neighbouring sample's bare result as a test condition.
        context = [row[0], header, context_for(chunk, location)]
        for i, value in enumerate(row[1:], 1):
            if i + 1 == location["column_index"]:
                continue
            if re.fullmatch(rf"{m.NUMBER}\s*(?:°\s*[A-Za-z]|[%‰]|[a-zA-ZμΩ]{{1,5}})", m.text(value)):
                context.append(value)
        if m._condition_mismatch(conditions, " | ".join(context)):
            return "未能从该行、表头或表注核实条件中的数值或单位"
    return ""


def _reading(scope):
    """Compare the measurement AND the uncertainty in the same printed base unit."""
    metric, obs = scope["metrics"][0], scope["measurement"]
    parts = m.parse_number(obs.get("raw_value", metric["value"]), obs.get("error"))
    if not parts:
        raise ValueError("invalid reading")
    power, unit = split_unit(metric.get("unit"))
    return (m.text(metric["metric"]), _decimal(parts[0], power), m.unit_key(unit),
            _decimal(parts[1], power) if parts[1] else None, m.text(obs.get("error_type")))


def _qualifiers(value):
    # Punctuation is not semantic. Preserve signed numbers, case, words and units.
    return tuple(re.findall(r"[+-]?\d+(?:\.\d+)?|[^\W\d]+|[^\w\s,;，；.]", m.text(value)))


def _contains(tokens, phrase):
    return any(tokens[i:i + len(phrase)] == phrase for i in range(len(tokens) - len(phrase) + 1))


def _grounded_notes(scopes, chunk, anchor):
    """Only source-backed alternatives can win. Do not union partial conditions."""
    notes = [[_qualifiers(phrase) for phrase in re.split(r"[,;，；]", m.text(s.get("conditions")))
              if phrase.strip()] for s in scopes]
    participants = {_qualifiers(s["measurement"].get("participant")) for s in scopes} - {()}
    if len(participants) > 1:
        return set()
    if all(n == notes[0] for n in notes):
        return set(range(len(notes)))
    # "with" vs "without" and "below" vs "above" can both contain the
    # identical short phrase. Never discard a change in polarity or bound.
    operators = re.compile(
        r"\b(?:no|not|without|except|excluding|absent|non|above|below|over|under|less|more|at least|at most)\b"
        r"|[<>≤≥≠]|不含|无|未|除外|非|高于|低于|以上|以下|至少|至多", re.I)
    if len({tuple(operators.findall(m.text(s.get("conditions")).casefold())) for s in scopes}) != 1:
        return set()
    # A qualifier may be in a heading, caption or the cell's own footnote.
    source = [_qualifiers(v) for v in (anchor["row"][0], anchor["header"], context_for(chunk, anchor),
                                     *[v for v in _applicable_notes(chunk, anchor) if not _PARENTHETICAL.search(v)])]
    def supported(phrase):
        return any(_contains(section, phrase) for section in source)

    # If two readings state different numeric conditions, prefer neither.
    def quantities(note):
        return sorted(t for phrase in note for t in phrase if re.search(r"\d", t))
    if len({tuple(quantities(n)) for n in notes}) != 1:
        return set()
    available = {i for i, n in enumerate(notes) if n and all(supported(x) for x in n)}
    # Require common qualifiers, allowing literal elaborations, not contradictory
    # words. Missing/unsupported phrasing is never copied into the chosen claim.
    def covers(a, b):
        return all(any(_contains(full, part) for full in a) for part in b)
    # A less specific common phrase may itself be on an unassigned version.
    # Require that it occurs verbatim in every reading, and keep only a version
    # whose extra words are present at the applicable location.
    common = any(n and all(covers(other, n) for other in notes) for n in notes)
    compared = [notes[j] for j in available] if common else notes
    if any(not (covers(a, b) or covers(b, a)) for a in compared for b in compared):
        return set()
    return available


def equivalent_choice(choices, record, pages):
    """A single, source-backed owner and one reading; pick an existing version, never synthesize one."""
    chunk = record.metadata.get("paper_chunk") or {}
    scopes = [o["claim"]["scope"] for o in choices]
    owners = {o["key"] for o, s in zip(choices, scopes) if not s.get("attribution_pending")}
    if len(owners) != 1:
        return ""
    owner = owners.pop()
    try:
        if len({_reading(scope) for scope in scopes}) != 1:
            return ""
    except (DecimalException, TypeError, ValueError, KeyError, IndexError):
        return ""
    anchor = m.provenance.locate(choices[0]["claim"], record)
    if anchor.get("issue") or not anchor.get("row") or not anchor.get("column_index"):
        return ""
    sample = sample_label(m.text(scopes[0].get("entity_name")), chunk, anchor)
    if not sample or not any(m.mentions(sample, v) for v in (anchor["row"][0], anchor["header"])):
        return ""
    eligible = []
    for i, (o, scope) in enumerate(zip(choices, scopes)):
        loc = m.provenance.locate(o["claim"], record)
        if (loc.get("issue") or not loc.get("quote_match") or scope.get("verification_issue")
                or any(loc.get(k) != anchor.get(k) for k in ("table_id", "page", "column_index", "row_index",
                                                            "value_part", "cell", "header"))
                or any(loc.get(k) != scope["provenance"][0].get(k) for k in ("row_index", "column_index"))
                or sample_label(m.text(scope.get("entity_name")), chunk, loc) != sample):
            return ""
        if scope.get("attribution_pending"):
            continue
        entity = scope.get("entity") or {}
        if entity.get("canonical_key") != owner or entity.get("title") != o["title"]:
            return ""
        eligible.append(i)
    grounded = _grounded_notes(scopes, chunk, anchor)
    eligible = [i for i in eligible if i in grounded]
    if not eligible:
        return ""
    # Include aliases from this document, never match by string similarity.
    target = pages.get(owner)
    if not target or not all(scopes[i].get("entity_type") == target["page_type"]
                             and choices[i]["title"] == target["title"] for i in eligible):
        return ""
    matches = set()
    caption = all(scopes[i].get("attribution_basis") == "table_caption" for i in eligible)
    for key, page in pages.items():
        if page["page_type"] != target["page_type"]:
            continue
        for name in (page["title"], *(page.get("aliases") or [])):
            if caption:
                if len(m.text(name)) >= 3 and m.mentions(name, chunk.get("caption")):
                    matches.add(key)
            elif m.text(name) == sample:
                matches.add(key)
    if matches != {owner}:
        return ""
    # Prefer a grounded, more informative reading. Stable ties keep the current one.
    best = max(eligible, key=lambda i: (bool(scopes[i]["measurement"].get("participant")),
                                        len(_qualifiers(scopes[i].get("conditions")))))
    return "current" if best == 0 else choices[best]["id"]
