#!/usr/bin/env python3
"""Run one MCP tool call and persist raw result JSON.

This helper executes an MCP tool request in a separate runner process.
"""

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

PROJECT_ROOT = str(Path(__file__).resolve().parents[1])
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from tcode_agent.atomic_storage import atomic_write_json
from tcode_agent.file_lock import FileLockTimeout, lock_file, unlock_file
from tcode_agent.mcp.executor_config import ensure_executor_mcp_env
from tcode_agent.mcp.manager_auto import MCPManager
from tcode_agent.runtime.job_input import decode_json_object
from tcode_agent.runtime.job_result import job_failure_reason


def _normalize_args(payload: dict, tool_name: str) -> dict:
    """Normalize common wrapped/stringified argument formats.

    Examples handled:
    - {"input_config": "{\"text\":\"x\"}"} -> {"text":"x"}
    - {"input_config": {"text":"x"}} -> {"text":"x"}
    - {"input": "{...}"} -> {"input": {...}}
    """
    normalized = dict(payload)

    for key in ("input", "input_config", "payload"):
        if key in normalized:
            normalized[key] = decode_json_object(normalized[key])

    # Some MCP tools (e.g. *_mcp_server wrappers) expect a single input_config object.
    keep_input_config_wrapper = str(tool_name or "").endswith("_mcp_server")

    if set(normalized.keys()) == {"input_config"} and isinstance(normalized["input_config"], dict):
        if keep_input_config_wrapper:
            return {"input_config": normalized["input_config"]}
        return normalized["input_config"]

    # Enforce stable schema for *_mcp_server tools even if caller sends flat args.
    if keep_input_config_wrapper and "input_config" not in normalized:
        return {"input_config": normalized}

    return normalized


def _read_result(path: Path) -> dict | None:
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return result if isinstance(result, dict) else None


def _result_outcome(result) -> tuple[bool, object]:
    if isinstance(result, dict) and result.get("isError"):
        return False, result.get("content")
    reason = job_failure_reason(result)
    return not reason, reason


def _report_result(output_path: Path, ok: bool, error: object, *, reuse_reason: str = "") -> int:
    receipt = {"ok": ok}
    if ok or reuse_reason:
        receipt["output_file"] = str(output_path)
    if not ok:
        receipt["error"] = error
    if reuse_reason:
        receipt.update(deduped=True, reason=reuse_reason)
    print(json.dumps(receipt, ensure_ascii=False))
    return 0 if ok else 1


async def _run(server: str, tool: str, args_obj: dict) -> dict:
    if not MCPManager.is_initialized():
        await MCPManager.initialize()

    async def _print_progress(payload: dict) -> None:
        if not isinstance(payload, dict):
            return
        current = payload.get("progress")
        total = payload.get("total")
        message = str(payload.get("message", "") or "").strip()
        if not message:
            if current is not None and total is not None:
                message = f"MCP progress {current}/{total}"
            elif current is not None:
                message = f"MCP progress {current}"
            else:
                return
        event = {
            "message": message,
            "current": current,
            "total": total,
            "stream": "mcp",
            "status": "running",
        }
        print(
            f"::tcode-progress {json.dumps(event, ensure_ascii=False)}",
            flush=True,
        )

    return await MCPManager.call_tool(
        server,
        tool,
        args_obj,
        progress_callback=_print_progress,
        progress_token=f"runner:{os.getpid()}:{server}:{tool}",
    )


async def _run_with_retries(server: str, tool: str, payload: dict, max_retries: int) -> dict:
    attempt = 0
    result = None
    try:
        while True:
            attempt += 1
            result = await _run(server, tool, payload)
            if not (isinstance(result, dict) and result.get("isError")):
                break

            if attempt > max_retries:
                break
            await asyncio.sleep(1)

        if isinstance(result, dict):
            # Attach lightweight provenance for debugging duplicate-trigger incidents.
            result.setdefault("runner_meta", {})
            if not isinstance(result.get("runner_meta"), dict):
                result["runner_meta"] = {}
            result["runner_meta"].update(
                {
                    "attempts": attempt,
                    "max_retries": max_retries,
                    "pid": os.getpid(),
                    "ts": time.time(),
                    "server": server,
                    "tool": tool,
                }
            )
        return result or {}
    finally:
        try:
            await MCPManager.close()
        except Exception:
            pass


def main() -> int:
    parser = argparse.ArgumentParser(description="Execute one MCP tool call and save result.")
    parser.add_argument("--server", required=True)
    parser.add_argument("--tool", required=True)
    parser.add_argument("--args-json", required=True)
    parser.add_argument("--output-file", required=True)
    parser.add_argument("--timeout-seconds", type=int, default=0)
    args = parser.parse_args()

    if args.timeout_seconds and args.timeout_seconds > 0:
        os.environ["TCODE_MCP_CALL_TIMEOUT_SECONDS"] = str(
            max(1, min(int(args.timeout_seconds), 24 * 60 * 60))
        )

    try:
        payload = json.loads(args.args_json)
        if not isinstance(payload, dict):
            raise ValueError("args-json must decode to an object")
        payload = _normalize_args(payload, args.tool)
    except Exception as exc:
        print(f"invalid args-json: {exc}")
        return 2

    output_path = Path(args.output_file)
    legacy_lock = Path(str(output_path) + ".lock")
    runner_lock = Path(str(output_path) + ".runner.lock")
    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        # Keep the sidecar inode. Closing the handle releases the OS lock even
        # if the runner exits before publishing a result.
        with runner_lock.open("a+b") as lock:
            waited = False
            try:
                lock_file(lock, blocking=False)
            except BlockingIOError:
                waited = True
                wait_seconds = max(1, int(os.environ.get("MCP_TOOL_RUNNER_DUP_WAIT_SECONDS", "900")))
                lock_file(lock, timeout=wait_seconds)
            try:
                # An older Runner uses an existence lock and removes it on exit.
                # Give it ownership while that marker remains.
                legacy_owner = legacy_lock.exists()
                previous = _read_result(output_path)
                if previous is not None:
                    ok, error = _result_outcome(previous)
                    if ok or waited or legacy_owner:
                        reason = "reuse_success" if ok else "reuse"
                        return _report_result(output_path, ok, error, reuse_reason=reason)
                if legacy_owner:
                    print("legacy runner lock present: remote outcome not confirmed")
                    return 1
                if waited:
                    print("duplicate runner exited without a result: remote outcome not confirmed")
                    return 1

                max_retries = max(0, int(os.environ.get("MCP_TOOL_RUNNER_MAX_RETRIES", "3")))
                resolved_config = ensure_executor_mcp_env(args.server)
                if resolved_config:
                    print(f"using executor MCP config for target server: {args.server} -> {resolved_config}")
                result = asyncio.run(_run_with_retries(args.server, args.tool, payload, max_retries))
                atomic_write_json(output_path, result, trailing_newline=True)
            finally:
                unlock_file(lock)
    except FileLockTimeout:
        print("duplicate runner wait timeout: output not ready")
        return 1
    except Exception as exc:
        print(f"mcp call failed: {exc}")
        return 1

    ok, error = _result_outcome(result)
    return _report_result(output_path, ok, error)


if __name__ == "__main__":
    raise SystemExit(main())
