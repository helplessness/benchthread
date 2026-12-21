"""Verify an ordered, read-only plan for a single native tab group or document.

This module never calls a tool. It can bind the next requested label only to
the current authorized native observation. The normal harness executes it.
"""
from __future__ import annotations

from dataclasses import replace
import json
import os
import re

from ..prompt.security import scan_prompt_text
from ..providers.base import ToolDefinition
from ..runtime.computer import COMPUTER_OBSERVATION_REF_PATTERN
from ..runtime.visual_region import select_region
from ..tools.builtin.computer_step import complete_table, observation_output, visual_request

_PAGE = re.compile(r"(?:第\s*([1-9]\d*)\s*页|\bpage\s+([1-9]\d*)\b)", re.I)
_PAGE_STATE = re.compile(r"(?:页码\s*[:：]?|\bpage)\s*(\d+)\s*(?:/|of)\s*(\d+)\s*$", re.I)
_ORDERED = re.compile(r"依次|按顺序|先.{0,80}?再|\bin order\b|\bthen\b", re.I)
_READ = re.compile(r"读取|读出|读数|查看|核对|显示|报告|抄录|提取|\b(read|extract|report|inspect)\b", re.I)
_BRANCH = re.compile(r"如果|若|除非|否则|仅当|只有|取决于|根据.{0,12}决定|直到|条件|每次.{0,6}等我|"
                     r"跳过|排除|除外|不[要准能得许用必]|禁止|勿|别[翻点看切]|编辑|修改|输入|写入|"
                     r"\b(if|unless|except|conditionally|until|skip|edit|type|write)\b", re.I)
# These constraints are enforced by construction. A different prohibition or
# a data-dependent condition always hands control back to the full planner.
_LIMIT = re.compile(
    r"(?:不(?:要|得|能|用|可|许|准)?|禁止|严禁|勿)(?:使用|操作|接管|移动|模拟)?"
    r"(?:鼠标|键盘|切(?:换)?(?:到)?前台|(?:修改|编辑)(?:文件|文档|数据|内容))"
    r"(?:(?:、|和|或|及)(?:鼠标|键盘|切(?:换)?(?:到)?前台|(?:修改|编辑)(?:文件|文档|数据|内容)))*"
    r"(?=[，。；,;.!！\s]|$)")
_STOP = re.compile(r"(?:如果|若)?(?:首次|第[一二三四1-4]次|任一|任何一步)?(?:切换|翻页|切表|导航|操作)"
                   r"(?:不成功|失败|未生效|不生效)(?:就|则|立即|请)?(?:停止|停下|中止)")
_MODAL = {"AXSheet", "AXDialog", "AXSystemDialog", "AXAlert", "AXPopover", "AXMenu"}
_TOKEN = re.compile(r"nav:[A-Fa-f0-9-]{36}:\d{1,2}")


def _page_number(match):
    return int(match[1] or match[2])


def _target_key(label, page):
    if not isinstance(label, str) or not label or len(label) > 160:
        return None
    if not page:
        return label
    match = _PAGE.fullmatch(label.strip())
    return _page_number(match) if match else None


def _safe_request(text, sensitive, restriction):
    if not isinstance(text, str) or not text or len(text) > 3000:
        return False
    cleaned = _LIMIT.sub("", _STOP.sub("", text))
    # Statements of existing access and checks of the selected page/tab
    # do not authorize any action. Labels still face the full sensitive filter.
    cleaned = re.sub(r"已授权|只允许后台|确认(?:切换|切表|翻页|选中|页码)", "", cleaned)
    return not (sensitive.search(cleaned) or restriction.search(cleaned) or _BRANCH.search(cleaned))


def with_read_choice(tools, intent, last):
    """Ask the planner for an explicit plan or null on the first discovery.

    This only changes the provider-facing copy of an already admitted schema.
    A missing plan never synthesizes permission for a click.
    """
    if (not isinstance(intent, dict) or getattr(last, "role", "") != "user"
            or intent.get("user_message_id") != getattr(last, "id", None)
            or intent.get("text") != getattr(last, "content", None) or getattr(last, "input_images", None)
            or any(os.getenv(name, "1") == "0" for name in (
                "TCODE_COMPUTER_LOOP", "TCODE_COMPUTER_AUTO_OBSERVE", "TCODE_COMPUTER_READ_SEQUENCE"))):
        return tools
    text = intent.get("text") or ""
    if not (isinstance(text, str) and len(text) <= 3000 and _READ.search(text) and _ORDERED.search(text)):
        return tools
    labels = re.findall(r'“[^”]+”|「[^」]+」|"[^"]+"|‘[^’]+’', text)
    pages = list(_PAGE.finditer(text))
    if len(pages) < 2 and len(labels) < 2:
        return tools
    admitted = {t.name for t in tools or [] if isinstance(t, ToolDefinition) and t.provider_id == "tcode.builtin"}
    if not {"computer_discover", "computer_observe", "computer_element_action"} <= admitted:
        return tools
    for i, tool in enumerate(tools):
        if (not isinstance(tool, ToolDefinition) or tool.provider_id != "tcode.builtin"
                or tool.name != "computer_discover" or "read_sequence" not in tool.parameters.get("properties", {})):
            continue
        schema = dict(tool.parameters)
        # A nullable *required* choice with a default of null was routinely
        # omitted by soft-schema providers. Keep null as an explicit opt-out
        # and put the decision before optional image/pagination parameters.
        props = dict(schema["properties"])
        sequence = dict(props.pop("read_sequence"))
        sequence.pop("default", None)
        schema["properties"] = {"read_sequence": sequence, **props}
        schema["required"] = sorted(set(schema.get("required", ())) | {"read_sequence"})
        result = list(tools)
        result[i] = replace(tool, parameters=schema, description=(
            "Start with read_sequence: give all ordered read targets (label and visual_question) "
            "or explicit null when inapplicable. " + tool.description))
        return result
    return tools


def _group(view, audit, *, navigation_feedback=False):
    """Require an independently complete native group even on a partial Cua tree."""
    n = view.get("native_navigation_count")
    title = view.get("window_title")
    if view.get("native_navigation_only") is True:
        # A post-click AX receipt only proves selection. It cannot discover a
        # target, attest a frame, supply coordinates, or answer a visual query.
        if (not navigation_feedback or not re.fullmatch(r"gui_[a-f0-9]{32}", str(audit.get("task_id", "")))
                or any(k in view for k in ("screenshot_frame_valid", "capture_id", "coordinate_contract",
                                          "visual_readout", "model_image", "model_image_path"))):
            return None
    elif view.get("screenshot_frame_valid") is not True:
        return None
    if (type(n) is not int or not 2 <= n <= 40 or not isinstance(title, str) or not title.strip()
            or view.get("degraded_reason") or view.get("file_panel") or view.get("image_contract_error")
            or view.get("on_current_space") is False
            or ((view.get("background_input") or {}).get("observation") or {}).get("frame_freshness") == "unknown"
            or not re.fullmatch(r"(?:target|window)_[a-f0-9]{32}", str(view.get("target_ref") or ""))
            or not re.fullmatch(COMPUTER_OBSERVATION_REF_PATTERN, str(view.get("observation_ref") or ""))
            or any(type(view.get(k)) is not int or view[k] <= 0 for k in ("pid", "window_id"))
            or any(type(audit.get(k)) is not int for k in ("epoch", "generation"))):
        return None
    elements = view.get("elements") or []
    if any(not isinstance(e, dict) or e.get("role") in _MODAL or e.get("subrole") in _MODAL
           or e.get("modal") for e in elements):
        return None
    nav = [r for r in elements if str(r.get("element_token", "")).startswith("nav:")]
    windows = [r for r in elements if r.get("role") == "AXWindow"]
    if len(nav) != n or len(windows) != 1:
        return None
    page = nav[0].get("role") == "AXPage"
    role, action = ("AXPage", "AXScrollToVisible") if page else ("AXRadioButton", "AXPress")
    items = {}
    for row in nav:
        key = _target_key(row.get("label"), page)
        if (not key or key in items or row.get("role") != role or row.get("actions") != [action]
                or row.get("enabled") is False or row.get("offscreen") or row.get("hidden")
                or not _TOKEN.fullmatch(row["element_token"])):
            return None
        items[key] = row
    tokens = {r["element_token"] for r in nav}
    if len(tokens) != n or len({t.rsplit(":", 1)[0] for t in tokens}) != 1:
        return None
    caption = str(windows[0].get("label") or windows[0].get("title") or "")
    if page:
        m = _PAGE_STATE.search(caption)
        if (not m or caption[:m.start()].rstrip(" –—-") != title or int(m[2]) != n
                or list(items) != list(range(1, n + 1)) or int(m[1]) not in items):
            return None
        selected = int(m[1])
    else:
        current = [key for key, r in items.items() if r.get("selected") is True]
        if caption != title or len(current) != 1:
            return None
        selected = current[0]
        areas = [r for r in elements if r.get("role") == "AXLayoutArea"]
        if areas and not any(str(r.get("label", "")).split(",")[0].strip() == selected for r in areas):
            return None
    # Some tab groups enumerate the selected tab last. Compare the complete
    # set of unique labels, then bind the new token rather than its old index.
    identity = (view["target_ref"], view["pid"], view["window_id"], title, view.get("screenshot_service_authorized"),
                audit["task_id"], audit["epoch"], audit["generation"], role, frozenset(items))
    return identity, items, selected, page


def named_table(rows, task):
    """Separate the header from records only with independent column evidence.

    Called after complete_table. Keep every cell, in order. Never infer a
    header from a row number alone or from a model-generated question.
    """
    if not rows or len(rows) < 2 or re.search(r"表头|标题行|物理行|工作表第\s*\d+\s*行|[A-Z]+\d+[:：][A-Z]+\d+", task):
        return None
    fields = rows[0]["cells"]
    if (len(fields) < 2 or not all(isinstance(c, str) and c == c.strip() and 0 < len(c) <= 64
                                    and re.search(r"[^\W\d_]", c) for c in fields)
            or len(set(c.casefold() for c in fields)) != len(fields)):
        return None
    # Require a pair of distinct, complete column names in the user's list.
    names = "|".join(map(re.escape, sorted(fields, key=len, reverse=True)))
    pair = re.search(rf"({names})\s*(?:、|，|,|和|及|与|\band\b)\s*({names})", task)
    if not pair or pair[1] == pair[2]:
        return None
    return {"columns": fields, "data_rows": [row["cells"] for row in rows[1:]]}


class NavigationRead:
    def __init__(self, identity, items, selected, targets, page, prefer_table, task=""):
        self.identity, self.items, self.selected = identity, items, selected
        self.targets, self.page = targets, page
        self.prefer_table = prefer_table
        self.task = task
        self.visits = []
        self.failed = False

    @classmethod
    def start(cls, call, meta, view, audit, text, sensitive, restriction):
        args = call.arguments or {}
        plan = args.get("read_sequence")
        if (not plan or os.getenv("TCODE_COMPUTER_READ_SEQUENCE", "1") == "0"
                or os.getenv("TCODE_COMPUTER_AUTO_OBSERVE", "1") == "0"
                or call.tool_name != "computer_discover" or args.get("observe_if_unique") is not True
                or not isinstance(plan, list) or not 2 <= len(plan) <= 4 or args.get("visual_question")
                or (meta.get("computer_discovery") or {}).get("window_target_ref") != view.get("target_ref")
                or not _safe_request(text, sensitive, restriction) or not _READ.search(text)
                or not _ORDERED.search(text)):
            return None
        group = _group(view, audit)
        if not group or view["window_title"] not in text:
            return None
        identity, items, selected, page = group
        # Resolve every named target *before* proposing even the first step.
        # Repeated references in the fields-to-read clause are not extra visits.
        positions = {}
        if page:
            for match in _PAGE.finditer(text):
                positions.setdefault(_page_number(match), match.start())
        else:
            for match in re.finditer(r'“([^”]+)”|「([^」]+)」|"([^"]+)"|‘([^’]+)’', text):
                key = next(g for g in match.groups() if g)
                if key in items:
                    positions.setdefault(key, match.start() + 1)
        targets = []
        for entry in plan:
            if not isinstance(entry, dict) or set(entry) - {"label", "visual_question", "visual_region"}:
                return None
            key = _target_key(entry.get("label"), page)
            question = entry.get("visual_question")
            if (key not in items or key not in positions or sensitive.search(items[key]["label"])
                    or restriction.search(items[key]["label"])
                    or ((page or visual_request(text)) and not question)
                    or (question is not None and (not isinstance(question, str) or not question.strip()
                        or len(question) > 400 or scan_prompt_text(question, source="desktop_question").blocked))):
                return None
            try:
                area = select_region(question, entry.get("visual_region"), task=text)
            except ValueError:
                return None
            targets.append((key, positions[key], question, area))
        if list(positions) != [t[0] for t in targets] or selected == targets[0][0]:
            return None
        prefer_table = not page and not visual_request(text) and any(
            e.get("role") == "AXTable" for e in view["elements"])
        if any(not t[2] for t in targets) and not complete_table(view["elements"]):
            return None
        return cls(identity, items, selected, targets, page, prefer_table, text)

    @property
    def done(self):
        return len(self.visits) == len(self.targets)

    def bind(self, view):
        key, position, question, area = self.targets[len(self.visits)]
        args = {"operation": "click_element", "delivery_mode": "background",
                "element_id": self.items[key]["element_token"], "target_ref": view["target_ref"],
                "observation_ref": view["observation_ref"]}
        if question:
            args["table_question" if self.prefer_table else "visual_question"] = question
            if area:
                args["visual_region"] = list(area)
        return args, position

    def matched_controls(self, previous, call, view, audit):
        """Check the new page or tab before sending any pixels for recognition."""
        if (self.done or self.failed or audit.get("operation") != "observe"
                or audit.get("status") != "completed_known"
                or view.get("observation_ref") == previous.get("observation_ref")):
            return None
        group = _group(view, audit, navigation_feedback=not self.targets[len(self.visits)][2])
        args, _ = self.bind(previous)
        if (not group or group[0] != self.identity or call.tool_name != "computer_element_action"
                or call.arguments != args):
            return None
        key = self.targets[len(self.visits)][0]
        _, current, selected, _ = group
        if (selected != key or selected == self.selected
                or current[key]["element_token"] == self.items[key]["element_token"]):
            return None
        return current

    def verified_navigation(self, previous, call, meta, view, audit):
        """Check the background delivery and fresh selection, without inferring any content."""
        write = meta.get("computer_audit") or {}
        sent = meta.get("computer") or {}
        current = self.matched_controls(previous, call, view, audit)
        if (not current or not meta.get("computer_dispatched")
                or not meta.get("computer_observation") or write.get("operation") != "click_element"
                or write.get("status") != "completed_known"
                or any(write.get(k) != audit.get(k) for k in ("epoch", "generation", "task_id"))
                or sent.get("route") != "accessibility_navigation"
                or (sent.get("action_receipt") or {}).get("delivery") != "background"):
            return None
        return current

    def verify(self, previous, call, meta, view, audit):
        """Only the full, verified action and observation can advance the sequence."""
        current = self.verified_navigation(previous, call, meta, view, audit)
        if not current:
            return False
        key, _, question, area = self.targets[len(self.visits)]
        evidence = {"verified_document": view["window_title"], "verified_target": current[key]["label"]}
        visual = view.get("visual_readout")
        native = self.prefer_table and complete_table(view.get("elements"))
        if question and not native:
            if (not isinstance(visual, dict) or not visual.get("text")
                    or visual.get("region") != (list(area) if area else None)):
                return False
            evidence.update(visual_question=question, visual_readout=visual["text"])
            if area:
                evidence["visual_region"] = list(area)
        if not self.page:
            table = observation_output(view).get("observed_table_rows")
            if table and (native or visual):
                grid = named_table(table, self.task) if native or complete_table(view.get("elements")) else None
                if grid:
                    evidence["observed_table"] = grid
                else:
                    evidence["observed_table_rows"] = table
            elif not visual:
                return False
        self.visits.append(evidence)
        self.items, self.selected = current, key
        return True

    def safe_evidence(self, view):
        # Scan the whole current projection, including recognition output, before
        # resolving the next action. The summary never contains actionable tokens.
        projection = observation_output(view)
        data = json.dumps(projection, ensure_ascii=False, separators=(",", ":"))
        return not scan_prompt_text(data, source="tool_result:computer_observe").blocked
