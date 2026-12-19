"""One model call may resolve a unique window or collect feedback for one write.

All reads use the same broker, turn, provider and image checks as explicit
observations. No write is retried, including when feedback fails.
"""
from __future__ import annotations

import json
import os
import re
import time
from typing import Any

from ...runtime.computer import (
    COMPUTER_OBSERVATION_REF_PATTERN,
    COMPUTER_WRITE_OPERATIONS,
)
from ...types import ToolResult


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _table_rows(elements: list, budget=4000):
    """Keep adjacent values together even when the element list is truncated."""
    tables, rows = {}, {}
    for item in elements:
        if not isinstance(item, dict):
            continue
        role, idx, parent = item.get("role"), item.get("element_index"), item.get("parent_index")
        if type(idx) is not int or (parent is not None and type(parent) is not int):
            continue
        if role == "AXTable":
            tables[idx] = item.get("label") or item.get("title") or idx
        elif role == "AXRow" and parent in tables:
            rows[idx] = {"table": tables[parent], "row": item.get("label"), "cells": []}
        elif role == "AXCell" and parent in rows:
            value = item.get("label") or item.get("value")
            rows[parent]["cells"].append(value if isinstance(value, (str, int, float)) else None)
    result = []
    for row in rows.values():
        if not row["cells"]:
            continue
        size = len(_json(row)) + 1
        if size > budget:
            break
        result.append(row)
        budget -= size
    return result


def visual_request(text):
    return bool(re.search(r"截图|截屏|截圖|看图|识图|图片|画面|视觉|颜色|标色|高亮|外观|图像|图表|"
                          r"screenshot|screen ?capture|\b(?:image|picture|visual|visually|chart)s?\b|colou?r|highlight",
                          str(text or ""), re.I))


def complete_table(elements):
    """Only skip a backup image read when all declared cells will reach the planner."""
    if not isinstance(elements, list):
        return False
    tables = [e for e in elements if isinstance(e, dict) and e.get("role") == "AXTable"]
    if len(tables) != 1:
        return False
    table = tables[0]
    shape = re.search(r"(?<!\d)(\d{1,5})\s*(?:行|rows?)\s*[,，]\s*(\d{1,4})\s*(?:列|columns?)\s*$",
                      str(table.get("label") or table.get("title") or ""), re.I)
    if not shape:
        return False
    height, width = map(int, shape.groups())
    rows = _table_rows(elements)
    if not (height >= 2 and width > 0 and len(rows) == height):
        return False
    # Duplicated or clipped AX cells cannot stand in for missing values,
    # even if the number of cells happens to match the declared dimensions.
    seen = set()
    for item in elements:
        if not isinstance(item, dict) or item.get("role") not in ("AXTable", "AXRow", "AXColumn", "AXCell"):
            continue
        index = item.get("element_index")
        if (type(index) is not int or index in seen or item.get("hidden")
                or item.get("content_truncated") or item.get("truncated") or item.get("protected")):
            return False
        seen.add(index)
    if len(seen) != 1 + height + width + height * width:
        return False
    children = [e for e in elements if isinstance(e, dict) and e.get("parent_index") == table.get("element_index")]
    if (sum(c.get("role") == "AXColumn" for c in children) != width
            or sum(c.get("role") == "AXRow" for c in children) != height):
        return False
    return all(str(r["row"]) == str(i) and len(r["cells"]) == width
               and all(value is not None and str(value).strip() for value in r["cells"])
               for i, r in enumerate(rows, 1))


def observation_output(public: dict) -> dict:
    """Use a single bounded AX projection; keep the full receipt for local guards."""
    out = {key: public[key] for key in (
        "target_ref", "observation_ref", "operation", "coordinate_contract", "screenshot_width",
        "screenshot_height", "image_attached_to_model_input", "app_name", "window_title",
        "text_observation_available", "actionable_elements_available", "actionable_element_count",
        "progress_evidence", "degraded_reason", "truncated", "elements_complete", "nodes_pending",
        "file_panel", "image_contract_error", "capture_privacy", "visual_readout", "_note",
    ) if key in public}
    freshness = ((public.get("background_input") or {}).get("observation") or {}).get("frame_freshness")
    if freshness:
        out["frame_freshness"] = freshness
    if isinstance(public.get("elements"), list):
        rows = []
        remaining = 22_000
        table = _table_rows(public["elements"])
        if table:
            out["observed_table_rows"] = table
            remaining -= len(_json(table))
        for item in public["elements"]:
            if not isinstance(item, dict):
                continue
            row = {k: item[k] for k in (
                "element_token", "element_id", "role", "subrole", "label", "title", "value", "description",
                "placeholder", "background_replace", "enabled", "selected", "focused", "expanded", "checked", "actions",
                "hidden", "offscreen", "required", "orientation", "modal",
            ) if k in item and item[k] is not None and item[k] != ""}
            if "value" in item and item["value"] == "":
                row["value"] = ""
            if isinstance(row.get("actions"), list):
                # AppKit sometimes returns multiline target addresses and
                # Objective-C selectors instead of AX action names.
                row["actions"] = [a for a in row["actions"] if isinstance(a, str) and "\n" not in a]
            if not row:
                continue
            size = len(_json(row)) + 1
            if size > remaining:
                out["elements_omitted"] = True
                # Preserve a useful token and a labelled excerpt even for a
                # text editor whose whole document is one large AX value.
                clipped = {key: value[:512] if key in {"value", "title", "description", "label"}
                           and isinstance(value, str) else value for key, value in row.items()}
                if row == clipped:
                    continue
                row = {**clipped, "content_truncated": True}
                size = len(_json(row)) + 1
                if size > remaining:
                    continue
            rows.append(row)
            remaining -= size
        out["elements"] = rows
    return out


def _only(result, key):
    public = result.metadata.get("computer") or {}
    page = public.get("page") or {}
    rows = public.get(key)
    if (not result.error and not (public.get("discovery") or {}).get("selection_required")
            and isinstance(rows, list) and len(rows) == 1
            and page.get("total") == 1 and page.get("cursor") == 0 and page.get("next_cursor") is None
            and isinstance(rows[0], dict) and rows[0].get("target_ref")):
        return rows[0]
    return None


def _stopped(context):
    abort = getattr(context, "abort", None)
    return abort is not None and abort.is_set()


def _can_observe(context, target, operation="observe", mode="background", **options):
    extra = context.extra or {}
    allowed = extra.get("__computer_read_allowed__")
    if _stopped(context) or os.getenv("TCODE_COMPUTER_AUTO_OBSERVE", "1") == "0":
        return False
    try:
        return allowed is None or allowed(context, {"operation": operation, "target_ref": target, "delivery_mode": mode, **options})
    except Exception:  # noqa: BLE001 - a failed policy callback cannot authorize an implicit read
        return False


def _attach_observation(result, read, target, previous=None):
    meta = result.metadata
    write_audit = meta["computer_audit"]
    audit = read.metadata.get("computer_audit") or {}
    observation = read.metadata.get("computer") or {}
    success = (not read.error and audit.get("status") == "completed_known" and audit.get("operation") == "observe"
               and not read.metadata.get("should_end_turn") and not read.metadata.get("outcome_unknown")
               and all(audit.get(key) == write_audit.get(key) for key in ("task_id", "epoch", "generation"))
               and observation.get("target_ref") == target
               and observation.get("observation_ref") != previous
               and re.fullmatch(COMPUTER_OBSERVATION_REF_PATTERN, str(observation.get("observation_ref") or "")))
    if not success:
        # A failed read must not turn a known write into a retryable tool error.
        code = read.error or audit.get("error_code") or "feedback_mismatch"
        meta.update(computer_feedback_error=code, computer_verification_pending=True, retryable=False)
        public = dict(meta["computer"])
        public.update(verification_required=True, next_operation="observe", feedback_error=code,
                      instruction="Action already dispatched. Do not replay. Observe this exact window if allowed.")
        if read.metadata.get("should_end_turn") or (code != "feedback_unavailable" and not read.metadata.get("retryable")):
            meta.update(should_end_turn=True, requires_final_summary=True, terminal_tool_error=True)
            public.update(next_operation="stop", instruction="Action already dispatched. Verification unavailable. Stop; never replay.")
        result.output = _json(public)
        return result
    meta["computer_observation"] = {"computer_audit": audit, "computer": observation}
    meta["model_images"] = read.metadata.get("model_images", [])
    if read.metadata.get("computer_visual_fingerprint"):
        meta["computer_visual_fingerprint"] = read.metadata["computer_visual_fingerprint"]
    meta.update(computer_verification_pending=False, retryable=False)
    meta.pop("recovery", None)
    meta.pop("verification_required", None)
    primary = meta["computer"]
    dispatched = {k: primary[k] for k in (
        "delivery", "effect", "route", "escalation", "input_mode", "action_receipt",
        "requested_chars", "delivered_chars", "synthesized_chars", "app_target_ref", "window_target_ref",
    ) if k in primary}
    dispatched["operation"] = write_audit["operation"]
    if (primary.get("action_receipt") or {}).get("delivery") == "background":
        dispatched.update(target_reobserved=True, foreground_change_expected=False, replay_allowed=False)
        meta["computer_background_feedback"] = {
            "target_reobserved": True, "foreground_change_expected": False, "replay_allowed": False,
        }
    result.output = _json({
        "dispatched": dispatched,
        "feedback": "Fresh observation below. Check the requested effect. Dispatch alone does not verify it. Never blindly replay.",
        **observation_output(observation),
    })
    return result


async def execute_step(execute_one, args, context) -> ToolResult:
    """Collect timings outside model-visible output and never mix identities."""
    start = time.monotonic()
    steps = []

    async def call(request, **kwargs):
        before = time.monotonic()
        response = await execute_one(request, context, **kwargs)
        audit = response.metadata.get("computer_audit") or {}
        steps.append({"operation": request["operation"], "elapsed_ms": round((time.monotonic() - before) * 1000),
                      "status": audit.get("status", "unavailable"), **(audit.get("timing") or {})})
        return response

    def finish(result):
        result.metadata["computer_timing"] = {"total_ms": round((time.monotonic() - start) * 1000), "steps": steps}
        return result

    request = dict(args)
    # A plan is a proposal to the turn loop, never an executable broker batch.
    if request["operation"] == "list_apps":
        request.pop("read_sequence", None)
    discover = request.pop("observe_if_unique", False)
    op = request["operation"]
    table_question = request.pop("table_question", None)
    question = (request.pop("visual_question", None) or table_question) if op != "observe" else None
    visual = {"visual_question": question, "require_image": True} if question else {}
    if op != "observe" and (area := request.pop("visual_region", None)) is not None:
        visual["visual_region"] = area
    if (op == "list_apps" and discover and (request.get("query") or "").strip()
            and not request.get("cursor") and os.getenv("TCODE_COMPUTER_AUTO_OBSERVE", "1") != "0"):
        result = await call(request, prefer_running=True)
    else:
        result = await call(request)
    if op in COMPUTER_WRITE_OPERATIONS and result.metadata.get("outcome_unknown"):
        result.metadata.update(should_end_turn=True, terminal_tool_error=True, retryable=False)
        return finish(result)
    if result.error or result.metadata.get("should_end_turn") or result.metadata.get("outcome_unknown"):
        return finish(result)
    if op == "list_apps" and discover:
        query = (request.get("query") or "").strip().casefold()
        app = _only(result, "apps")
        if (not query or not app or app.get("running") is not True
                or query not in {str(name).casefold() for name in [app.get("name"), app.get("bundle_id"),
                                                                   *app.get("aliases", [])] if name}):
            return finish(result)
        if not _can_observe(context, app["target_ref"], "list_windows"):
            return finish(result)
        windows = await call({"operation": "list_windows", "target_ref": app["target_ref"]})
        window = _only(windows, "windows")
        if (not window or window.get("is_on_screen") is False or window.get("on_current_space") is False
                or not _can_observe(context, window["target_ref"], **visual)):
            return finish(windows)
        read = await call({"operation": "observe", "target_ref": window["target_ref"], **visual})
        read.metadata["computer_discovery"] = {"app_target_ref": app["target_ref"], "window_target_ref": window["target_ref"]}
        return finish(read)
    if op not in COMPUTER_WRITE_OPERATIONS:
        return finish(result)
    meta = result.metadata
    audit = meta.get("computer_audit") or {}
    public = meta.get("computer") or {}
    action = audit.get("action_id")
    target = public.get("window_target_ref") if op == "activate_app" else request.get("target_ref")
    if (not target or not action or not meta.get("computer_dispatched") or audit.get("operation") != op
            or audit.get("status") != "completed_known"
            or not _can_observe(context, target, mode=request.get("delivery_mode", "background"), **visual)):
        return finish(result)
    try:
        read = await call({"operation": "observe", "target_ref": target, **visual,
                           "delivery_mode": request.get("delivery_mode", "background")}, feedback_for=action,
                          **({"prefer_table": True} if table_question else {}))
        if _stopped(context):
            read = ToolResult(title="Stopped", output="", error="cancelled")
        return finish(_attach_observation(result, read, target, request.get("observation_ref")))
    except Exception:  # noqa: BLE001 - never turn a known dispatch into a retryable write
        # Cancellation propagates (CancelledError is a BaseException). A
        # formatting/transport failure after the write still owns its receipt.
        return finish(_attach_observation(result, ToolResult(title="Read failed", output="", error="feedback_failed"), target))
