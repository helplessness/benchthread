"""Aggregate only numeric phase timings and known event types from desktop logs."""
from __future__ import annotations

import argparse
import json
import math
import sys
from collections import Counter, defaultdict, deque
from pathlib import Path
from statistics import median

MARKER = "[Computer timing] "
BROWSER_MARKER = "[Browser timing] "
_BROWSER_ACTIONS = {"open", "navigate", "observe", "scroll", "press", "fill", "type", "click",
                    "get", "wait", "snapshot", "screenshot", "text", "back", "forward", "reload"}
_BROWSER_FLAGS = ("early_read", "early_link", "link_rechecked", "fonts_pending", "scroll_restored",
                  "target_verified", "viewport_verified", "scroll_seeded", "offset_corrected", "images_pending",
                  "saw_pending_fonts", "layout_shift", "scroll_budget_elapsed",
                  "continued_scroll", "early_position", "scroll_rechecked", "settled_inline")
_BROWSER_COUNTS = ("deferred_reads", "prepared_reads", "queued_assets", "startup_waits",
                   "promoted_fonts", "scroll_samples", "scroll_requests")
_BROWSER_PHASES = ("total_ms", "host_ms", "dispatch_ms", "settle_ms", "observation_ms", "target_wait_ms",
                   "search_recovery_ms", "link_recovery_ms", "capture_ms", "scroll_probe_ms", "reflow_wait_ms", "scroll_document_wait_ms",
                   "first_byte_ms", "response_end_ms", "interactive_ms", "dom_ready_ms")
DEFAULT_LOG = Path.home() / "Library/Application Support/TCode Desktop/logs/backend.log"
_OPERATIONS = {
    "activate_app", "click_at", "click_element", "double_click", "list_apps", "list_windows", "observe",
    "open_menu", "press_key", "right_click", "scroll", "select_option", "set_value", "type_text",
    "status", "release_control",
}
_SOURCES = {"planner", "stream", "conditional", "decision", "finish", "handoff", "host",
            "read_sequence", "read_summary", "read_stop", "local_control_proof"}
_PHASES = ("observed_cycle_ms", "between_tools_ms", "cycle_ms", "setup_ms", "tool_setup_ms",
           "model_step_ms", "first_text_ms", "first_command_ms",
           "decision_ms", "dispatch_overhead_ms", "total_ms")
_STEPS = ("elapsed_ms", "host_ms", "approval_ms", "preflight_ms", "dispatch_ms", "change_wait_ms", "vision_ms",
          "navigation_ax_ms", "navigation_surface_ms", "navigation_enumerate_ms", "page_ax_ms")


def timing_rows(lines, *, browser=False):
    marker = BROWSER_MARKER if browser else MARKER
    for line in lines:
        if marker not in line:
            continue
        try:
            row = json.loads(line.partition(marker)[2])
        except (ValueError, RecursionError):
            continue
        if browser:
            if (isinstance(row, dict) and isinstance(row.get("action"), str)
                    and row["action"] in _BROWSER_ACTIONS and type(row.get("total_ms")) in (int, float)):
                sample = {key: row[key] for key in (*_BROWSER_PHASES, "action") if key in row}
                for flag in _BROWSER_FLAGS:
                    if type(row.get(flag)) is int and row[flag] == 1:
                        sample[flag] = 1
                for count in _BROWSER_COUNTS:
                    if type(row.get(count)) is int and 0 < row[count] <= 128:
                        sample[count] = row[count]
                yield {**sample, "source": "browser"}
        elif isinstance(row, dict) and any(key in row for key in _PHASES):
            yield row


def summary(rows):
    """p95 uses nearest rank, even for small samples. Never echo log strings."""
    groups = defaultdict(list)
    sources = Counter()
    statuses = Counter()
    readouts = Counter()

    def collect(prefix, item, fields):
        for key in fields:
            value = item.get(key)
            if type(value) in (float, int) and 0 <= value <= 86_400_000:
                groups[prefix + "." + key].append(value)

    for item in rows:
        if item.get("source") == "browser" and isinstance(item.get("action"), str) and item["action"] in _BROWSER_ACTIONS:
            sources["browser"] += 1
            for flag in _BROWSER_FLAGS:
                if type(item.get(flag)) is int and item[flag] == 1:
                    readouts[flag] += 1
            for count in _BROWSER_COUNTS:
                if type(item.get(count)) is int and 0 < item[count] <= 128:
                    readouts[count] += item[count]
            collect("all", item, _BROWSER_PHASES)
            collect(item["action"], item, _BROWSER_PHASES)
            continue
        source = item.get("source", "planner" if "model_step_ms" in item else "host")
        source = source if isinstance(source, str) and source in _SOURCES else "other"
        sources[source] += 1
        collect("all", item, _PHASES)
        collect(source, item, ("model_step_ms", "cycle_ms"))
        steps = item.get("steps") or []
        if not isinstance(steps, list):
            continue
        if (len(steps) == 3 and all(isinstance(step, dict) and step.get("operation") == operation
                                    and step.get("status") == "completed_known"
                                    for step, operation in zip(steps, ("list_apps", "list_windows", "observe")))):
            collect("discovery_and_observation", item, ("total_ms",))
        for i, step in enumerate(steps):
            if not isinstance(step, dict):
                continue
            operation = step.get("operation")
            if not isinstance(operation, str) or operation not in _OPERATIONS:
                continue
            status = step.get("status")
            statuses[status if isinstance(status, str) and status in {
                "completed_known", "failed_known", "rejected", "outcome_unknown", "cancelled"
            } else "other"] += 1
            collect(operation, step, _STEPS)
            if operation == "observe":
                attempts = step.get("vision_requests")
                if type(attempts) is int and attempts in (1, 2):
                    readouts["vision_requests"] += attempts
                    if attempts == 2:
                        readouts["vision_retries"] += 1
                for key in ("vision_cache_hit", "vision_region", "native_table_hit", "navigation_veto"):
                    if type(step.get(key)) is int and step[key] == 1:
                        readouts[key] += 1
            if i and operation == "observe" and isinstance(steps[0], dict) and steps[0].get("operation") != "list_apps":
                collect("feedback", step, _STEPS)
                collect("action_and_feedback", item, ("total_ms",))
    stats = {}
    for key, samples in sorted(groups.items()):
        samples.sort()
        stats[key] = {"n": len(samples), "p50_ms": median(samples), "p95_ms": samples[math.ceil(.95 * len(samples)) - 1]}
    return {"samples": sum(sources.values()), "sources": dict(sources), "operations": dict(statuses),
            "readouts": dict(readouts), "timings": stats}


def main():
    parser = argparse.ArgumentParser(description="汇总 Computer Use 分段耗时，不输出操作内容。")
    parser.add_argument("path", nargs="?", default=str(DEFAULT_LOG), help="backend.log 路径，或用 - 读取标准输入")
    parser.add_argument("--last", type=int, default=100, help="最近的计时行数，0 表示全部")
    parser.add_argument("--json", action="store_true", help="输出 JSON 统计")
    parser.add_argument("--browser", action="store_true", help="统计内置浏览器操作和文档加载耗时")
    args = parser.parse_args()
    if args.last < 0:
        parser.error("--last 不能为负数")
    try:
        stream = sys.stdin if args.path == "-" else Path(args.path).expanduser().open(encoding="utf8", errors="replace")
        try:
            report = summary(deque(timing_rows(stream, browser=args.browser), maxlen=args.last or None))
        finally:
            if stream is not sys.stdin:
                stream.close()
    except OSError as error:
        parser.error(f"无法读取计时日志（{type(error).__name__}）")
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    elif not report["samples"]:
        print("未找到计时样本。使用内置浏览器后再查看。" if args.browser else "未找到计时样本。载入新版本并使用电脑控制后再查看。")
    else:
        print(f"共 {report['samples']} 条计时记录", report["sources"])
        if not args.browser:
            print("宿主操作结果", report["operations"])
        if report["readouts"]:
            print("页面读取统计" if args.browser else "窗口读数统计", report["readouts"])
        print(f"{'metric':<38} {'n':>6} {'p50 ms':>12} {'p95 ms':>12}")
        for key, sample in report["timings"].items():
            print(f"{key:<38} {sample['n']:>6} {sample['p50_ms']:>12.1f} {sample['p95_ms']:>12.1f}")


if __name__ == "__main__":
    main()
