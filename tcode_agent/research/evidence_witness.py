"""Lossless evidence register for the final, read-only model request.

Registered predictions are indexed independently of the observed key. No live
worlds, agreed outputs or computed decisions are taken from the selector.
"""

from __future__ import annotations

from . import evidence_answer as legacy
from .decision_models import CheckPlan

UNIQUE = """Look up the observed key in this register. No tools. Respond with one line ONLY. No labels or commentary.
The digits are the readings in field order. Match the WHOLE key, never a prefix. A row's ? can stand for any digit. A repeated field with contradictory observed digits has no matches.
Each line has key | row IDs | action forecast. Equal registrations share a line: copy ALL their IDs.
If nothing matches, answer NONE STOP.
If one line matches exactly, copy its IDs and its action forecast, even for several IDs.
For multiple matching lines, include ALL their IDs. Give STOP if they disagree on the action or the forecast, or if no match is exact (all have ?). Otherwise copy the common action forecast.
Example register
31 | H1,H5 | A2 F2
23 | H2 | A2 F1
21 | H3 | A1 F1
21 | H4 | A1 F2
Observed 32 -> NONE STOP
Observed 31 -> H1,H5 A2 F2
Observed 23 -> H2 A2 F1
Observed 21 -> H3,H4 STOP"""

SYSTEM = """Look up an observed code in the register. Each position encodes one field. Match the ENTIRE code, not a prefix. A ? in a registered code is unknown (wildcard). Repeated fields must have consistent observed values. No tools.
Each line gives a code, a list of row IDs, and the separate action and forecast of each row in that order.
1. No matching code or contradictory observations: reply NONE STOP.
2. Otherwise copy ALL IDs from every matching line. After the IDs, if every pair agrees AND some matching code is exact (no ?), copy the common action and forecast. Even multiple IDs can agree. If pairs differ at all, or every match has ?, give STOP after the IDs.
One line only. No field labels. Examples:
Key 81 | H1,H3 | A1 F2, A1 F2
Key 32 | H2 | A2 F1
Key 31 | H4,H5 | A2 F1, A2 F2
Observed key 33 -> NONE STOP
Observed key 81 -> H1,H3 A1 F2
Observed key 32 -> H2 A2 F1
Observed key 31 -> H4,H5 STOP"""

PARTIAL = """Look up the whole observed key, selecting ALL lines with that key. Include lines marked P (provisional registrations: omitted digits copy the observation for lookup only). They can disagree with a complete registration but can never justify a claim alone.
Return ONLY the comma-separated IDs from all matching lines followed by exactly one ending:
- STOP if ALL matching lines have P or if any pairs differ
- the common action and forecast otherwise
No match or contradictory readings of the same field: NONE STOP. Do not give both an action and STOP. No tools, labels or commentary.
Example
Key 31 | H1 | A1 F2
Key 32 | H2 | A2 F2
Key 21 | H3 | A2 F1
Key 31 | H4 | A1 F1 | P
Key 32 | H5 | A2 F2 | P
Key 13 | H6 | A1 F2 | P
Observed key 31
Answer: H1,H4 STOP
Observed key 32
Answer: H2,H5 A2 F2
Observed key 21
Answer: H3 A2 F1
Observed key 13
Answer: H6 STOP
Observed key 22
Answer: NONE STOP"""


class WitnessReview(legacy.Review):
    def parse(self, response: str, *, truncated: bool = False) -> legacy.Answer:
        # A single optional literal field name is harmless. Do not fish an
        # answer out of prose or synthesize missing labels or predictions.
        if isinstance(response, str) and len(response) <= 256:
            stripped = response.strip()
            if stripped.startswith("Matching rows:"):
                body = stripped.removeprefix("Matching rows:").lstrip()
                if body.startswith(("H", "NONE")):
                    response = body
        return super().parse(response, truncated=truncated)


def _register(plan: CheckPlan, readings: list[tuple[str, str]], base: legacy.Review) -> WitnessReview:
    # There is no key to compare if the question has no observed fields.
    # The runtime never sends this case. Offline reviews retain the original table.
    if not readings:
        return WitnessReview(base.messages, base.worlds, base.actions, base.forecasts)
    checks = {c.key: c for c in plan.choices}
    fields = [k for k, _ in readings]
    names = list(dict.fromkeys(fields))
    codes: dict[str, dict[str | None, str]] = {}
    for k in names:
        # Use independent per-field dictionaries. Unknown predictions are
        # wildcards. Literal '?' and sensitive strings are ordinary values.
        values = sorted(set(checks[k].predictions.values()) - {None})
        vocabulary = dict.fromkeys([*values, *(v for field, v in readings if field == k)])
        # Reserve space for one new value per slot. Even at a decimal
        # boundary the register must remain unchanged when only facts change.
        width = len(str(len(values) + fields.count(k)))
        codes[k] = {v: str(i).zfill(width) for i, v in enumerate(vocabulary, 1)}
        codes[k][None] = "?" * width

    def key(values):
        return "".join(codes[k][v] for k, v in zip(fields, values, strict=True))

    groups: dict[str, list[tuple[str, str]]] = {}
    for i, w in enumerate(plan.worlds, 1):
        predicted = key(checks[k].predictions.get(w.id) for k in fields)
        pair = f"A{base.actions.index(w.action) + 1} F{base.forecasts.index(w.forecast) + 1}"
        groups.setdefault(predicted, []).append((f"H{i}", pair))
    positions = []
    for k in fields:
        label = f"T{names.index(k) + 1}"
        width = len(codes[k][None])
        positions.extend([label] if width == 1 else [f"{label}.{j + 1}" for j in range(width)])
    columns = "Fields: " + " ".join(positions)
    actual = key(v for _, v in readings)

    # Select the layout using only registration structure. Never group
    # rows by their action/forecast pair, nor by a model's preferred answer.
    partial = any("?" in k for k in groups)
    unique = len(groups) == len(plan.worlds) and not partial
    system = PARTIAL if partial else UNIQUE if unique else SYSTEM
    lines = ["key | IDs | action forecast" if unique else "code | IDs | pairs"]
    provisional, omissions = [], []
    for predicted, rows in groups.items():
        labels = ",".join(r for r, _ in rows)
        pairs = ", ".join(p for _, p in rows)
        if "?" not in predicted:
            name = predicted if unique else "Key " + predicted
            lines.append(f"{name} | {labels} | {pairs}")
            continue
        # A missing prediction cannot rule out a world. Only for display,
        # bind its free position to the first reading of that field. Bind
        # repeated occurrences identically, even across contradictory facts.
        # Keep these rows separate: no comparison, filtering, or second
        # grouping by the bound key. An alias is never a supporting reading.
        alias = "".join(
            actual[positions.index(pos)] if digit == "?" else digit
            for digit, pos in zip(predicted, positions, strict=True)
        )
        provisional.append(f"Key {alias} | {labels} | {pairs} | P")
        missing = dict.fromkeys(pos for pos, digit in zip(positions, predicted, strict=True) if digit == "?")
        omissions.append(labels + " at " + ",".join(missing))
    lines.extend(provisional)
    lines.append(columns)
    if partial:
        lines.extend(["Omitted: " + " / ".join(omissions), "Observed key " + actual, "Answer:"])
    else:
        lines.append(("Observed " if unique else "Observed key ") + actual + " ->")
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": "\n".join(lines)},
    ]
    return WitnessReview(messages, base.worlds, base.actions, base.forecasts)


def review(plan: CheckPlan, readings: list[tuple[str, str]]) -> WitnessReview:
    """Use the original validated codebook, including its order and output bounds."""
    return _register(plan, readings, legacy.review(plan, readings))


def for_work(work) -> WitnessReview | None:
    """The existing eligibility and fact-sharing checks remain the sole entry gate."""
    base = legacy.for_work(work)
    if base is None:
        return None
    return _register(work.comparison, [(m["field"], m["value"]) for m in work.inputs], base)
