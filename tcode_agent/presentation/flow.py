"""Turn a short ordered process with exceptions into an editable canvas."""
from __future__ import annotations

from unicodedata import east_asian_width
from xml.etree import ElementTree as ET

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from .canvas import NS, CanvasError, Part


class Branch(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    when: str = Field(min_length=1, max_length=48)
    action: str = Field(min_length=1, max_length=80)
    to: str = Field(min_length=1, max_length=48)


class Step(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    label: str = Field(min_length=1, max_length=48)
    description: str = Field(default="", max_length=500)
    branches: list[Branch] = Field(default_factory=list, max_length=3)


_STEPS = TypeAdapter(list[Step])


def _short(text: str, units: int) -> str:
    """Fit labels in the overview. The bound part retains the full text."""
    used = 0
    for i, char in enumerate(text):
        used += 2 if east_asian_width(char) in {"W", "F"} else 1
        if used > units:
            return text[:max(1, i - 1)] + "…"
    return text


def render_flow(source: str, style: str) -> tuple[str, list[Part]]:
    steps = _STEPS.validate_json(source, strict=True)
    if not 2 <= len(steps) <= 12:
        raise CanvasError("flow_requires_2_to_12_steps")
    numbers = {step.label: i for i, step in enumerate(steps, 1)}
    if len(numbers) != len(steps):
        raise CanvasError("flow_step_labels_must_be_unique")
    clay = style == "clay"
    accent, tint, radius = ("#73558D", "#F2E9FA", "17") if clay else ("#10654E", "#E9F6EF", "6")
    heights = [max(1, len(s.branches)) * 76 for s in steps]
    width = 506 if any(s.branches for s in steps) else 222
    svg = ET.Element("svg", xmlns=NS, viewBox=f"0 0 {width} {sum(heights) + 4}")
    parts = []

    def box(key, label, description, x, y, w, h, color, fill):
        parts.append(Part(element_id=key, label=label, description=description))
        group = ET.SubElement(svg, "g", id=key)
        ET.SubElement(group, "rect", x=str(x), y=str(y), width=str(w), height=str(h),
                      rx=radius, fill=fill, stroke=color, **{"stroke-width": "1.5"})
        return group

    def text(group, x, y, value, size, color):
        node = ET.SubElement(group, "text", x=str(x), y=str(y), fill=color, **{
            "font-size": str(size), "font-weight": "600", "text-anchor": "middle",
            "dominant-baseline": "central",
        })
        node.text = value

    row = 2
    for i, step in enumerate(steps, 1):
        height = heights[i - 1]
        y = row + height // 2
        if i < len(steps):
            bottom = row + height + heights[i] // 2 - 26
            ET.SubElement(svg, "line", x1="111", y1=str(y + 25), x2="111", y2=str(bottom - 6),
                          stroke=accent, **{"stroke-width": "2"})
            ET.SubElement(svg, "polygon", points=f"105,{bottom-9} 117,{bottom-9} 111,{bottom}", fill=accent)
        summary = step.description or step.label
        if i < len(steps):
            summary += " · 正常进入「" + steps[i].label + "」"
        main = box(f"step_{i}", step.label, summary, 12, y - 25, 198, 50, accent, tint)
        ET.SubElement(main, "circle", cx="38", cy=str(y), r="15", fill=accent)
        text(main, 38, y, str(i), 17, "#FFFFFF")
        text(main, 129, y, _short(step.label, 14), 19, "#242A39")
        for j, branch in enumerate(step.branches):
            target = numbers.get(branch.to)
            if not target and branch.to not in {"结束", "end"}:
                raise CanvasError("flow_branch_to_must_match_a_step_label_or_end")
            outcome = "结束"
            if target:
                direction = "回到" if target <= i else "转到"
                outcome = f"{direction} {target} · {branch.to}"
            cy = row + j * 76 + 38
            ET.SubElement(svg, "polyline", points=f"210,{y} 231,{y} 231,{cy} 245,{cy}",
                          stroke="#A86526", fill="none", **{"stroke-width": "2"})
            ET.SubElement(svg, "polygon", points=f"243,{cy-5} 251,{cy} 243,{cy+5}", fill="#A86526")
            note = f"{branch.when} → {branch.action}"
            alternate = box(f"branch_{i}_{j+1}", branch.when, f"{note} · {outcome}",
                            253, cy - 31, 241, 62, "#C88B4D", "#FFF5E6")
            # Keep the condition readable when the combined action would be cut off.
            headline = note if _short(note, 23) == note else branch.when
            text(alternate, 374, cy - 12, _short(headline, 23), 18, "#783F0D")
            text(alternate, 374, cy + 12, _short(outcome, 25), 16, "#704F34")
        row += height
    return ET.tostring(svg, encoding="unicode"), parts
