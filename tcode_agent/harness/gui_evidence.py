"""Local, read-only proofs for closed desktop requests. No action selection."""

from __future__ import annotations

import json
import re

from ..prompt.security import scan_prompt_text
from ..tools.builtin.computer_step import _table_rows, complete_table

# Full utterance matches only. Never turn a clause in a compound request into
# a completion, or use window text as an instruction or a reported value.
_VALUE = r"[\w .()+\-]{1,64}"
_PREFIX = r"(?:请)?(?:帮我)?(?:在后台|后台)?"
_SELECT = re.compile(_PREFIX + rf"(选中|选择|切换到|勾选|取消勾选)\s*[“「\"]({_VALUE})[”」\"]\s*(选项卡|选项|复选框|标签页)?[。.]?")
_FILTER = re.compile(_PREFIX + rf"(?:将|把)?(?:表格|列表)(?:按|中的)\s*[“「\"]({_VALUE})[”」\"]\s*"
                     rf"(?:筛选为|过滤为|筛选到)\s*[“「\"]({_VALUE})[”」\"](?:[，,]?\s*(?:告诉我|返回)(?:结果|剩余)?行数)?[。.]?")
_LIST = re.compile(_PREFIX + rf"(?:在)?列表(?:中|里)?(?:只显示|筛选出?|过滤出?)包含\s*[“「\"]({_VALUE})[”」\"]\s*"
                   r"的(?:条目|项目|结果)(?:[，,]?\s*(?:告诉我|返回)(?:剩余|结果)?(?:条数|数量))?[。.]?")
_RISK = {"AXMenu", "AXPopover", "AXAlert", "AXSheet", "AXSystemDialog", "AXDialog", "AXSecureTextField",
         "AXBusyIndicator", "AXProgressIndicator"}


def label(row):
    return str(row.get("label") or row.get("title") or row.get("description") or "").strip()


def scope(view, audit):
    values = (audit.get("task_id"), audit.get("epoch"), audit.get("generation"),
              view.get("target_ref"), view.get("pid"), view.get("window_id"))
    if (audit.get("operation") != "observe" or audit.get("status") != "completed_known"
            or not all(isinstance(s, str) and s for s in (values[0], values[3], view.get("observation_ref")))
            or not all(type(i) is int and i >= 0 for i in (*values[1:3], *values[4:]))
            or not values[4] or not values[5]):
        return None
    return values


def complete(view):
    progress = view.get("progress_evidence") or {}
    rows = view.get("elements") or []
    return (view.get("elements_complete") is True and bool(view.get("result_fingerprint"))
            and progress.get("kind") == "ax_target_semantics" and progress.get("semantic_coverage") == "complete"
            and view.get("on_current_space") is not False and view.get("capture_privacy") != "withheld"
            and view.get("screenshot_frame_valid") is not False
            and not any(view.get(key) for key in ("file_panel", "image_contract_error", "visual_readout", "nodes_pending",
                                                  "degraded_reason", "elements_omitted", "truncated", "native_navigation_only"))
            and ((view.get("background_input") or {}).get("observation") or {}).get("frame_freshness") != "unknown"
            and isinstance(rows, list) and 0 < len(rows) <= 600 and all(
                isinstance(r, dict) and not any(r.get(k) for k in ("secure", "protected", "modal", "content_truncated", "truncated"))
                and r.get("role") not in _RISK and r.get("subrole") not in _RISK for r in rows))


def control(view, token=None, name=None):
    rows = view.get("elements") or []
    matches = [r for r in rows if (r.get("element_token") == token if token else name and label(r) == name)]
    if len(matches) != 1:
        return None
    row = matches[0]
    if (not label(row) or row.get("enabled") is not True or row.get("hidden") or row.get("offscreen")
            or sum(label(e) == label(row) for e in rows) != 1):
        return None
    return row


def _filtered(before, after, column, needle):
    # A field echo, a spinner, or a reduced row count alone proves nothing.
    # Require the same header and exactly the requested subset, duplicates
    # included, in two tables with complete, independently declared shapes.
    data = []
    for view in (before, after):
        rows = view["elements"]
        if not complete_table(rows) or any(e.get("role") in ("AXCell", "AXRow") and e.get("hidden") for e in rows):
            return None
        data.append([r["cells"] for r in _table_rows(rows)])
    old, new = data
    if old[0] != new[0] or old[0].count(column) != 1 or not (1 < len(new) < len(old)):
        return None
    index = old[0].index(column)
    if [r for r in old[1:] if r[index] == needle] == new[1:]:
        return len(new) - 1
    return None


def _list_rows(view):
    """Only a flat fully enumerated AX list with an independent count."""
    rows = view["elements"]
    lists = [r for r in rows if r.get("role") == "AXList"]
    if len(lists) != 1 or lists[0].get("hidden"):
        return None
    root = lists[0]
    index = root.get("element_index")
    count = root.get("row_count", root.get("child_count"))
    if type(index) is not int or type(count) is not int or not 1 <= count <= 256:
        return None
    children = [r for r in rows if r.get("parent_index") == index]
    ids = {r.get("element_index") for r in children}
    if (len(children) != count or len(ids) != count or index in ids or any(type(i) is not int for i in ids)
            or any(r.get("parent_index") in ids for r in rows)
            or any(r.get("role") not in {"AXRow", "AXStaticText"} or r.get("hidden") or not label(r) for r in children)):
        return None
    return label(root), [label(r) for r in children]


def prove_result(text, call, before, before_audit, meta):
    """Return a narrow answer only from an exact dispatched action and fresh readback."""
    after = (meta.get("computer_observation") or {}).get("computer") or {}
    app = before.get("app_name")
    if isinstance(app, str) and app and app == after.get("app_name") and re.fullmatch(_VALUE,app):
        text = re.sub(r"^(?:请)?(?:帮我)?(?:在)?"+re.escape(app)+r"\s*(?:中|里)\s*", "", text, count=1)
    select, filtering, listing = _SELECT.fullmatch(text), _FILTER.fullmatch(text), _LIST.fullmatch(text)
    if not (select or filtering or listing) or call.tool_name != "computer_element_action":
        return None
    args = call.arguments or {}
    written = meta.get("computer_audit") or {}
    dispatched = meta.get("computer") or {}
    feedback = meta.get("computer_observation") or {}
    audit = feedback.get("computer_audit") or {}
    receipt = dispatched.get("action_receipt") or {}
    identity = scope(before, before_audit)
    if (not identity or identity != scope(after, audit) or not complete(before) or not complete(after)
            or any(written.get(k) != audit.get(k) for k in ("task_id", "epoch", "generation"))
            or before.get("observation_ref") == after.get("observation_ref")
            or not before.get("window_title") or before.get("window_title") != after.get("window_title")
            or before.get("app_name") != after.get("app_name") or args.get("visual_question") or args.get("table_question")
            or before["result_fingerprint"] == after["result_fingerprint"]
            or not meta.get("computer_dispatched") or written.get("status") != "completed_known"
            or (meta.get("computer_background_feedback") or {}).get("target_reobserved") is not True
            or receipt.get("delivery") != "background" or receipt.get("effect") not in {"confirmed", "unverifiable"}
            or dispatched.get("escalation") or dispatched.get("route") == "synthetic_events"
            or any(meta.get(k) for k in ("outcome_unknown", "computer_feedback_error", "computer_verification_pending",
                                         "model_images", "should_end_turn", "permission_denied"))
            or args.get("target_ref") != before["target_ref"] or args.get("observation_ref") != before["observation_ref"]
            or args.get("operation") != written.get("operation") or args.get("delivery_mode") == "foreground"):
        return None
    old = control(before, args.get("element_id"))
    new = control(after, name=label(old)) if old else None
    if not old or not new or old.get("role") != new.get("role"):
        return None
    for view in (before, after):
        raw = json.dumps(view["elements"], ensure_ascii=False, separators=(",", ":"))
        if len(raw) > 100_000 or scan_prompt_text(raw, source="tool_result:computer_observe").blocked:
            return None
    if select and written["operation"] == "click_element":
        op, name, kind = select.groups()
        if name != label(old):
            return None
        if op in ("勾选", "取消勾选"):
            key, expected = "checked", op == "勾选"
            if old["role"] != "AXCheckBox" or kind not in (None, "复选框"):
                return None
        else:
            key, expected = "selected", True
            if old["role"] not in ("AXTab", "AXRadioButton", "AXRow") or kind == "复选框":
                return None
            if kind in ("选项卡", "标签页") and old["role"] == "AXRow":
                return None
            if old["role"] in ("AXTab", "AXRadioButton") and any(
                    r is not new and r.get("role") == old["role"] and r.get("parent_index") == new.get("parent_index")
                    and r.get("selected") is not False for r in after["elements"]):
                return None
        if old.get(key) is (not expected) and new.get(key) is expected:
            return f"已{op}“{name}”，后台回读已核实。"
    if (filtering or listing) and written["operation"] == "set_value":
        column, needle = filtering.groups() if filtering else ("", listing[1])
        if (old["role"] not in ("AXTextField", "AXSearchField") or label(old) not in (column, column+"筛选", "筛选", "过滤")
                or args.get("text") != needle or new.get("value") != needle or old.get("value") != ""):
            return None
        if listing:
            original, current = _list_rows(before), _list_rows(after)
            if (original and current and original[0] == current[0] and 0 < len(current[1]) < len(original[1])
                    and [s for s in original[1] if needle in s] == current[1]):
                return f"筛选后共 {len(current[1])} 项，已逐项核实都包含“{needle}”。"
            return None
        count = _filtered(before, after, column, needle)
        if count:
            return f"已按“{column}”筛选为“{needle}”，回读核实了全部 {count} 行结果。"
    return None
