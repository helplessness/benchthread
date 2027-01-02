"""submit_job proxy helpers for MCP tool calls.

This module owns only the simplified `submit_job` adapter:
`target_server` + `target_tool` + target args -> the session owner's Job Protocol.
The actual LOCAL issue creation, submit payload construction, and dedupe live in
`_symphony.py` so submit_job proxy and direct routed MCP calls share one path.
"""

from __future__ import annotations

import asyncio
import difflib
import json
import copy
import os
import sqlite3
from pathlib import Path
from typing import Any, Optional

from ..runtime.job_input import decode_json_object
from ..runtime.shared_tracker import SharedTracker
from ..tools.base import ToolContext
from ..types import ToolResult
from ..delegation import build_permission_delegation_metadata
from ._utils import (
    _async_submit_should_end_turn,
    _check_human_review_required,
    _context_control_workdir,
    _context_workspace_claims,
    _extract_local_identifier_from_job_protocol_args,
    _get_turn_guard,
    _issue_matches_workspace_claims,
    _list_server_tool_names,
    _map_issue_state_to_job_status,
    _set_turn_guard,
    _turn_guard_submission_lock,
)
from .route_permissions import agents_allowed_to_route_server, get_agent_allowed_routed_servers


class _ProxyTool:
    def __init__(
        self,
        *,
        server_name: str,
        tool_name: str,
        description: str = "",
        input_schema: Optional[dict] = None,
    ):
        self.server_name = server_name
        self._tool_name = tool_name
        self._description = description
        self._input_schema = input_schema or {}

    @property
    def description(self) -> str:
        return self._description

    async def _enqueue_symphony_local_issue(
        self,
        *,
        target_server: str,
        target_tool: str,
        tool_args: dict,
        context: ToolContext,
    ) -> dict[str, Any]:
        from ._symphony import enqueue_symphony_local_issue

        return await enqueue_symphony_local_issue(
            server_name=target_server,
            tool_name=target_tool,
            normalized_args=tool_args,
            context=context,
            description=self.description,
            input_schema=self._input_schema,
        )


async def proxy_submit_job(
    *,
    server_name: str,
    tool_name: str,
    description: str,
    input_schema: dict,
    args: dict,
    context: ToolContext,
    site_tool=None,
    bound=False,
) -> Optional[ToolResult]:
    proxy = site_tool or _ProxyTool(
        server_name=server_name,
        tool_name=tool_name,
        description=description,
        input_schema=input_schema,
    )
    return await _proxy_submit_job(proxy, args, context, bound=bound)


def proxy_local_issue_job_query(
    *,
    server_name: str,
    tool_name: str,
    args: dict,
    context: ToolContext,
) -> Optional[ToolResult]:
    proxy = _ProxyTool(server_name=server_name, tool_name=tool_name)
    return _proxy_local_issue_job_query(proxy, args, context)


def _same_path(left: str, right: str) -> bool:
    try:
        return (
            Path(left).expanduser().resolve(strict=False)
            == Path(right).expanduser().resolve(strict=False)
        )
    except Exception:
        return str(left or "").strip() == str(right or "").strip()


def _extract_contract_payload(result: Any) -> dict[str, Any]:
    """Reject MCP errors before unwrapping contract metadata."""
    if not isinstance(result, dict):
        return {}
    if result.get("isError", False) is not False:
        raise ValueError("MCP契约查询返回错误或错误标记无效，未接受声明或参数校验")
    for key in ("structuredContent", "result", "data"):
        nested = result.get(key)
        if isinstance(nested, dict):
            if set(nested) == {"result"} and isinstance(nested.get("result"), dict):
                return nested["result"]
            return nested
    content = result.get("content")
    if isinstance(content, list):
        for item in content:
            if not isinstance(item, dict):
                continue
            parsed = decode_json_object(str(item.get("text") or ""))
            if isinstance(parsed, dict):
                return parsed
    return result


def _target_contract_validation_enabled() -> bool:
    raw = str(os.environ.get("TCODE_TARGET_CONTRACT_VALIDATION", "true") or "true")
    return raw.strip().lower() in {"1", "true", "yes", "on"}


async def _validate_target_args_contract(
    *,
    target_server: str,
    target_tool: str,
    tool_args: dict[str, Any],
    context: Optional[ToolContext] = None,
) -> Optional[ToolResult]:
    """Validate final target arguments through the lightweight job contract tool."""
    binding = getattr(context, "_experiment_run", None)
    if not binding and not _target_contract_validation_enabled():
        return None

    try:
        from .manager_auto import MCPManager
        from ._utils import _context_workspace_claims
        from .personal_binding import async_entry
        from .custom_targets import registered_target
        declaration = registered_target(context, target_server, target_tool)
        claims = (_context_workspace_claims(context) if declaration or async_entry(target_server)
                  or os.environ.get("TCODE_INTERNAL_JOB_PROTOCOL_URL") else {})
        from .dynamic_headers import snapshot
        business_args, _ = snapshot(target_server, tool_args, context)
        validation_args = business_args
        if declaration or async_entry(target_server):
            # Validate the eventual wire shape without granting an upload.
            from .custom_targets import validation_arguments
            validation_args = validation_arguments(context, target_server, target_tool, business_args)

        if not MCPManager.is_initialized():
            await MCPManager.initialize()
        request = MCPManager.call_tool(
            "job-protocol-mcp",
            "describe_target_tool",
            {
                "input": {
                    "target_server": target_server,
                    "target_tool": target_tool,
                    "detail": "compact",
                    "fields": [],
                    "arguments": validation_args,
                    **claims,
                    **({'issuer': 'tcode', 'subject': claims.get('user_id', '')} if claims else {}),
                }
            },
        )
        raw = await asyncio.wait_for(request, 10) if binding else await request
        payload = _extract_contract_payload(raw)
        if binding:
            from ..research.experiment_rounds import CHANGED, contract_id
            if (binding.target != (target_server, target_tool) or payload.get("ok") is not True
                    or contract_id(payload) != binding.contract):
                return ToolResult(title="实验运行", output="", error=CHANGED,
                                  metadata={"submission_state": "submission_not_sent", "retryable": False})
    except Exception as exc:
        if binding:
            from ..research.experiment_rounds import UNAVAILABLE
            return ToolResult(title="实验运行", output="", error=UNAVAILABLE,
                              metadata={"submission_state": "submission_not_sent", "retryable": False})
        return ToolResult(
            title=f"{target_server}.{target_tool}",
            output="",
            error=(
                "Target tool contract validation is unavailable; the async task was not queued. "
                f"Restart or check job-protocol-mcp: {exc}"
            ),
            metadata={
                "validation": "target_contract_unavailable",
                "target_server": target_server,
                "target_tool": target_tool,
            },
        )

    if payload.get('ok') and isinstance(payload.get('parameter_sources'), dict):
        from ._utils import _check_context_workspace_conflicts
        try:
            _check_context_workspace_conflicts(target_server, business_args, context,
                                              tool_name=target_tool, sources=payload['parameter_sources'])
        except ValueError as exc:
            return ToolResult(title=f'{target_server}.{target_tool}', output='', error=str(exc),
                              metadata={'validation': 'target_argument_conflict', 'retryable': False})

    if not payload.get("ok", False):
        return ToolResult(
            title=f"{target_server}.{target_tool}",
            output="",
            error=(
                "Target tool contract is unavailable or unknown; the async task was not queued: "
                f"{payload.get('message') or payload.get('error') or 'unknown contract error'}"
            ),
            metadata={
                "validation": "target_contract_error",
                "target_server": target_server,
                "target_tool": target_tool,
                "contract": payload,
            },
        )

    validation = payload.get("validation")
    if not isinstance(validation, dict):
        return ToolResult(
            title=f"{target_server}.{target_tool}",
            output="",
            error="Target tool contract returned no validation result; the async task was not queued.",
            metadata={
                "validation": "target_contract_malformed",
                "target_server": target_server,
                "target_tool": target_tool,
                "contract_schema_hash": payload.get("schema_hash", ""),
            },
        )
    if validation.get("valid") is True:
        from ..workspace.input_resources import PUBLISHED_INPUT_TARGETS, pin_input_file_contract
        pair = (target_server, target_tool)
        published = (not declaration
                     and ("files" in payload or "files_hash" in payload))
        if pair in PUBLISHED_INPUT_TARGETS or async_entry(target_server) or published:
            try:
                pin_input_file_contract(context, target_server, target_tool, payload)
            except ValueError as exc:
                return ToolResult(title="计算输入声明不可用", output="", error=str(exc))
        from ..presentation.research_result import pin_contract
        pin_contract(context, target_server, target_tool, payload)
        return None

    if binding:
        from ..research.experiment_rounds import INVALID
        return ToolResult(title="实验运行", output="", error=INVALID,
                          metadata={"submission_state": "submission_not_sent", "retryable": False})
    errors = validation.get("errors") if isinstance(validation.get("errors"), list) else []
    summaries: list[str] = []
    for item in errors[:6]:
        if not isinstance(item, dict):
            continue
        field = str(item.get("field") or "arguments")
        message = str(item.get("message") or item.get("type") or "invalid value")
        summaries.append(f"{field}: {message}")
    return ToolResult(
        title=f"{target_server}.{target_tool}",
        output="",
        error=(
            "Target arguments failed pre-submit validation; the async task was not queued. "
            + ("; ".join(summaries) or "Invalid target arguments.")
        ),
        metadata={
            "validation": "target_arguments_invalid",
            "submission_state": "submission_not_sent",
            "target_server": target_server,
            "target_tool": target_tool,
            "contract_schema_hash": payload.get("schema_hash", ""),
            "errors": errors,
        },
    )


def _candidate_local_issue_workdirs(context: ToolContext) -> list[str]:
    candidates: list[str] = []

    def _append(value: Any) -> None:
        text = str(value or "").strip()
        if not text:
            return
        if any(_same_path(existing, text) for existing in candidates):
            return
        candidates.append(text)

    extra = getattr(context, "extra", None)
    if not isinstance(extra, dict):
        extra = {}

    workdir = _context_control_workdir(context)
    _append(workdir)
    _append(extra.get("workspace_root"))
    _append(extra.get("workdir"))

    server_workdir = str(os.environ.get("TCODE_WORKDIR") or "").strip()
    claims = _context_workspace_claims(context)
    tenant_id, user_id, workspace_id = (claims[key] for key in ("tenant_id", "user_id", "workspace_id"))
    if server_workdir and tenant_id and user_id and workspace_id:
        configured_root = str(os.environ.get("TCODE_USER_WORKDIRS_ROOT", "") or "").strip()
        workspace_root = Path(configured_root) if configured_root else Path(server_workdir) / "workdirs"
        if not workspace_root.is_absolute():
            workspace_root = Path(server_workdir) / workspace_root
        _append(workspace_root / tenant_id / user_id / workspace_id)

    # Workspace-scoped tracker DBs are often under
    # <server-workdir>/workdirs/<tenant>/<user>/<workspace>. Also check the server
    # workdir because older/local flows can materialize tasks there.
    if workdir:
        try:
            current = Path(workdir).expanduser().resolve(strict=False)
            for parent in (current, *current.parents):
                if parent.name == "workdirs":
                    _append(parent.parent.as_posix())
                    break
        except Exception:
            pass

    _append(server_workdir)
    try:
        _append(Path(__file__).resolve().parents[2].as_posix())
    except Exception:
        pass
    return candidates


def _find_local_issue_for_job_query(
    identifier: str,
    context: ToolContext,
) -> tuple[Optional[dict[str, Any]], list[str]]:
    checked: list[str] = []
    claims = _context_workspace_claims(context)
    control_workdir = _context_control_workdir(context)
    for workdir in _candidate_local_issue_workdirs(context):
        db_path = SharedTracker.db_path(workdir)
        if str(db_path) in checked:
            continue
        checked.append(str(db_path))
        try:
            if not db_path.is_file():
                continue
            issue = SharedTracker.find_symphony_issue(identifier, workdir)
        except (OSError, sqlite3.Error):
            continue
        if issue and _issue_matches_workspace_claims(
            issue, claims, trusted_store=bool(control_workdir) and _same_path(workdir, control_workdir),
        ):
            return issue, checked
    return None, checked


_EXPERIMENT = "_tcode_research_experiment"
_SOURCE = "_tcode_research_from_run"
_LEGACY_SOURCE = "_tcode_boltz_from_run"
_LINK_KEYS = {_EXPERIMENT, _SOURCE, _LEGACY_SOURCE}


def _take_link(work):
    """Reserve only host envelope fields. Nested business JSON stays literal."""
    if not _LINK_KEYS.intersection(work):
        return "", "", None
    experiment = work.pop(_EXPERIMENT, None)
    has_source = _SOURCE in work or _LEGACY_SOURCE in work
    source = work.pop(_SOURCE) if _SOURCE in work else work.pop(_LEGACY_SOURCE, "")
    if (_LEGACY_SOURCE in work or not isinstance(experiment, str) or not experiment.strip()
            or not isinstance(source, str) or has_source and not source.strip()):
        return "", "", ToolResult(title="实验运行", output="", error="请明确选择实验和唯一的来源运行，未提交。")
    return experiment, source, None


def _simplified_submit_args(args: dict, *, site=False) -> tuple[Optional[dict], Optional[ToolResult]]:
    raw_args = dict(args or {})
    # Some providers wrap the entire call in one JSON-encoded arguments field.
    # Unwrap only that unambiguous envelope; target-level arguments stay intact.
    if set(raw_args) == {'arguments'}:
        envelope = raw_args['arguments']
        for _ in range(2):
            if not isinstance(envelope, str):
                break
            try:
                envelope = json.loads(envelope)
            except (ValueError, TypeError):
                break
        if isinstance(envelope, dict):
            raw_args = envelope
    if site:
        # A published tool can itself declare input, payload, arguments or
        # retry_policy. Only unwrap one unambiguous protocol envelope. Never
        # apply desktop aliases, strip arguments or decode business strings.
        if len(raw_args) == 1 and next(iter(raw_args)) in ("input", "input_config", "payload"):
            raw_args = decode_json_object(next(iter(raw_args.values())))
        routes = ("target_server", "target_tool")
        if not isinstance(raw_args, dict) or not all(
            isinstance(raw_args.get(k), str) and raw_args[k].strip() for k in routes
        ):
            return None, ToolResult(title="异步任务", output="", error="请明确选择本站的服务和工具，尚未提交。")
        return {"target_server": raw_args["target_server"], "target_tool": raw_args["target_tool"],
                "target_args": {k: v for k, v in raw_args.items() if k not in routes}}, None
    for key in ("input", "input_config", "payload"):
        if key in raw_args:
            raw_args[key] = decode_json_object(raw_args[key])

    raw = (
        raw_args.get("input")
        or raw_args.get("input_config")
        or raw_args.get("payload")
        or raw_args
    )
    if isinstance(raw, str):
        raw = decode_json_object(raw)
    # An ambiguous envelope must not discard a link and fall through to an
    # ordinary submission. Only inspect host envelopes, never arbitrary JSON.
    ambiguous = ToolResult(title="实验运行", output="", error="实验引用必须与目标一起明确提供，未提交。")
    if raw is not raw_args and _LINK_KEYS.intersection(raw_args):
        return None, ambiguous
    if not isinstance(raw, dict):
        return None, None
    if any(isinstance(value, dict) and value is not raw and _LINK_KEYS.intersection(value)
           for key, value in raw_args.items() if key in ("input", "input_config", "payload")
           and not (key == "input_config" and isinstance(raw_args.get("input"), dict))):
        return None, ambiguous

    # Accept the legacy split shape produced by older skills/docs:
    # {"input_config": {"target_server": "...", "target_tool": "..."}, "input": {...args...}}
    # and normalize it to the simplified flat shape.
    if isinstance(raw_args.get("input_config"), dict) and isinstance(raw_args.get("input"), dict):
        input_config = dict(raw_args["input_config"])
        input_payload = dict(raw_args["input"])
        if _LINK_KEYS.intersection(input_config, input_payload):
            return None, ambiguous
        merged = dict(input_payload)
        for key in (
            "target_server",
            "target_tool",
            "server_name",
            "tool_name",
            "server",
            "tool",
            "run_id",
            "workdir",
            "task_type",
            "expected_artifacts",
            "timeout_seconds",
            "retry_policy",
            "continuation_policy",
            *_LINK_KEYS,
        ):
            if key in input_config:
                merged[key] = input_config[key]
        raw = merged

    route_keys = {
        "target_server",
        "target_tool",
        "server_name",
        "tool_name",
        "server",
        "tool",
    }
    nested_keys = ("input", "input_config", "payload")
    route_in_raw = any(key in raw for key in route_keys)
    nested_key = next(
        (key for key in nested_keys if isinstance(raw.get(key), dict)),
        "",
    )
    if nested_key:
        nested = dict(raw[nested_key])
        route_in_nested = any(key in nested for key in route_keys)
        if (_LINK_KEYS.intersection(raw, nested) or
                (not route_in_raw and route_in_nested and _LINK_KEYS.intersection(raw)) or
                (route_in_raw == route_in_nested and _LINK_KEYS.intersection(nested))):
            return None, ambiguous
        if route_in_raw and not route_in_nested:
            merged = dict(nested)
            for key, value in raw.items():
                if key not in nested_keys:
                    merged[key] = value
            raw = merged
        elif not route_in_raw and route_in_nested:
            raw = nested

    if "command" in raw and _LINK_KEYS.intersection(raw):
        return None, ToolResult(title="实验运行", output="", error="实验运行需要已声明的目标，未提交。")
    if "command" in raw:
        if os.environ.get("TCODE_INTERNAL_JOB_PROTOCOL_URL"):
            return None, ToolResult(title="异步提交", output="", error="内置 Job Protocol 不接受 command 字段，未执行任务。")
        # Legacy external job-protocol payloads keep their existing path.
        return None, None

    work = dict(raw)
    target_server = ""
    target_tool = ""
    for key in ("target_server", "server_name", "server"):
        if key in work:
            target_server = str(work.pop(key) or "").strip()
            break
    for key in ("target_tool", "tool_name", "tool"):
        if key in work:
            target_tool = str(work.pop(key) or "").strip()
            break

    if not target_server or not target_tool:
        return None, ToolResult(
            title="submit_job",
            output="",
            error=(
                "Simplified submit_job requires 'target_server' and 'target_tool'. "
                "Use describe_target_tool to inspect the selected tool's business fields."
            ),
        )

    continuation_policy = str(work.pop("continuation_policy", "") or "").strip().lower()
    if continuation_policy not in {"", "notify", "auto", "store_only"}:
        return None, ToolResult(
            title="submit_job",
            output="",
            error=(
                "continuation_policy must be one of: notify, auto, store_only"
            ),
        )

    # Remove submit_job schema fields that are not target tool arguments.
    for key in (
        "run_id",
        "workdir",
        "task_type",
        "expected_artifacts",
        "timeout_seconds",
        "retry_policy",
    ):
        work.pop(key, None)

    call_values = work.pop('_tcode_context', None)
    experiment_id, source_run_id, error = _take_link(work)
    if error:
        return None, error
    if call_values is not None:
        work = {**work, '_tcode_context': call_values}
    return {
        "target_server": target_server,
        "target_tool": target_tool,
        "target_args": work,
        "continuation_policy": continuation_policy,
        "research_experiment_id": experiment_id,
        "source_protein_run_id": source_run_id,
    }, None


async def _validate_target_tool(
    *,
    target_server: str,
    target_tool: str,
) -> Optional[ToolResult]:
    try:
        available_tools = await _list_server_tool_names(target_server)
    except Exception:
        available_tools = set()

    if not available_tools or target_tool in available_tools:
        return None

    suggestions = difflib.get_close_matches(
        target_tool, sorted(available_tools), n=3, cutoff=0.6
    )
    hint = f" 你可能想用: {', '.join(suggestions)}" if suggestions else ""
    return ToolResult(
        title="submit_job",
        output="",
        error=(
            f"Unknown target_tool '{target_tool}' for server '{target_server}'."
            f" Available tools: {', '.join(sorted(available_tools))}.{hint}"
        ),
        metadata={
            "validation": "target_tool_not_found",
            "target_server": target_server,
            "target_tool": target_tool,
            "available_tools": sorted(available_tools),
            "suggestions": suggestions,
        },
    )


async def _register_async_completion_watcher(
    *,
    identifier: str,
    target_server: str,
    target_tool: str,
    context: ToolContext,
    protein_run: Optional[dict[str, Any]] = None,
    continuation_policy: str = "notify",
    submission_arguments: Optional[dict[str, Any]] = None,
) -> None:
    if not identifier:
        return
    try:
        from ..runtime.async_watcher import (
            is_injected,
            register as watcher_register,
            start_watcher,
        )

        if is_injected(identifier):
            return
        if protein_run:
            try:
                from ..workspace.async_protein_run import needs_terminal_recovery

                if not needs_terminal_recovery(protein_run, identifier):
                    return
            except Exception:
                pass
        workdir = _context_control_workdir(context)
        context_extra = (
            dict(context.extra)
            if isinstance(getattr(context, "extra", None), dict)
            else {}
        )
        parent_session_id = str(context_extra.get("parent_session_id") or "").strip()
        origin_turn_id = str(context_extra.get("turn_id") or "").strip()
        if not origin_turn_id:
            for message in reversed(list(getattr(context, "messages", []) or [])):
                if str(getattr(message, "role", "") or "").strip().lower() != "user":
                    continue
                origin_turn_id = str(getattr(message, "id", "") or "").strip()
                if origin_turn_id:
                    break
        from ..runtime.async_resume import capture_task_context
        task_context = await capture_task_context(context)
        if submission_arguments is not None:
            task_context["submission_arguments"] = copy.deepcopy(submission_arguments)
        watcher_register(
            job_identifier=identifier,
            session_id=(
                parent_session_id
                or str(getattr(context, "session_id", "") or "").strip()
            ),
            target_server=str(target_server or "").strip(),
            target_tool=str(target_tool or "").strip(),
            workdir=workdir,
            protein_run=dict(protein_run or {}),
            origin_turn_id=origin_turn_id,
            origin_request_id=str(
                context_extra.get("origin_request_id")
                or context_extra.get("request_id")
                or ""
            ).strip(),
            continuation_policy=continuation_policy,
            task_context=task_context,
        )
        await start_watcher(
            workdir=workdir,
            agent_event_emitter=(context.extra or {}).get("__agent_event_emit__")
            if getattr(context, "extra", None)
            else None,
        )
    except Exception:
        pass


def _personal_candidate(args):
    """Identify only an unambiguous, locally configured public target."""
    from .personal_binding import async_entry
    candidate, _ = _simplified_submit_args(args, site=True)
    if candidate and async_entry(candidate["target_server"]):
        return candidate
    return None


async def _proxy_submit_job(
    self, args: dict, context: ToolContext, *, bound=False
) -> Optional[ToolResult]:
    """Apply common admission before touching either owner's files or queue."""
    from .site_targets import current_catalog
    station = current_catalog()
    site_tool = bool((getattr(self, "_metadata", None) or {}).get("siteTurn"))
    if site_tool != (station is not None):
        return ToolResult(title="异步任务", output="", error="本轮工具授权已变化，未提交任务。")
    candidate = None
    if bound:
        values = dict(args)
        experiment, source, error = _take_link(values)
        parsed = {"target_server": self.server_name, "target_tool": self._tool_name, "target_args": values,
                  "research_experiment_id": experiment, "source_protein_run_id": source}
    else:
        candidate = None if site_tool else _personal_candidate(args)
        parsed, error = (candidate, None) if candidate else _simplified_submit_args(args, site=site_tool)
    if error is not None:
        return error
    if parsed is None:
        if site_tool:
            return ToolResult(title="异步任务", output="", error="请先选择本站可用的计算工具，尚未提交。")
        if callable((getattr(context, "extra", None) or {}).get("__goal_checkpoint__")):
            return ToolResult(title="目标计算申请", output="请提供明确的 target_server、target_tool 和参数后申请审核；未执行计算。", error="goal_review_requires_target")
        return None

    target_server = str(parsed["target_server"])
    target_tool = str(parsed["target_tool"])
    from ..protocol.legacy_jobs import LOCAL_CHANNEL_SERVERS
    if target_server.strip().lower() in LOCAL_CHANNEL_SERVERS.values():
        return ToolResult(title="本机专用任务", output="", error="请在原入口核对本次范围并明确同意")
    from ..runtime.async_resume import assert_submission_allowed
    try:
        assert_submission_allowed(target_server, target_tool)
    except PermissionError as exc:
        return ToolResult(title="恢复已有结果", output="", error=str(exc), metadata={"async_resume_replay_blocked": True})
    if site_tool:
        if _LINK_KEYS.intersection(parsed["target_args"]):
            return ToolResult(title="实验运行", output="", error="本站队列不接受本机实验引用，未提交。")
        # A station owns its queue and immutable inputs. Do not look up a
        # desktop alias, upload a path, or create an additional LOCAL issue.
        allowed = get_agent_allowed_routed_servers(context, (target_server, target_tool), station=True)
        if allowed is not None and target_server.lower() not in allowed:
            return ToolResult(title="异步任务", output="", error="当前助手未获准使用该站点工具。")
        if callable((getattr(context, "extra", None) or {}).get("__goal_checkpoint__")):
            return ToolResult(title="异步任务", output="", error="本站任务需由用户在普通会话中提交。")
        return await station.call(self, parsed, context)
    from .custom_targets import configured_alias
    target_alias = configured_alias(target_server, context)
    target_server_key = target_alias.lower()
    if target_server_key in LOCAL_CHANNEL_SERVERS.values():
        return ToolResult(title="本机专用任务", output="", error="请在原入口核对本次范围并明确同意")
    from .executor_config import desktop_async_opted_in
    from ..protocol.legacy_jobs import desktop_queue_only
    if desktop_queue_only(target_server_key) and not desktop_async_opted_in(target_server_key):
        return ToolResult(title="异步服务尚未配置", output="",
                          error="请先在 MCP 设置中启用此异步服务并测试 Job Protocol 连接，未提交任务。")
    try:
        assert_submission_allowed(target_server_key, target_tool)
    except PermissionError as exc:
        return ToolResult(title="恢复已有结果", output="", error=str(exc), metadata={"async_resume_replay_blocked": True})
    literal = False
    if candidate:
        # Select the route before applying legacy field aliases. A business
        # object named input must never select a different service.
        allowed = get_agent_allowed_routed_servers(context, (target_alias, target_tool))
        if allowed is not None and target_server_key not in allowed:
            return ToolResult(title="异步任务", output="", error="当前助手未获准使用该服务。")
        from ..workspace.input_resources import input_file_contract, prepare_input_file_contract
        try:
            await prepare_input_file_contract(target_server, target_tool, candidate["target_args"], context)
        except ValueError as exc:
            return ToolResult(title="计算输入声明不可用", output="", error=str(exc))
        literal = (input_file_contract(context, target_server, target_tool) or {}).get("literal_arguments")
        if literal:
            experiment, source, error = _take_link(parsed["target_args"])
            if error:
                return error
            parsed.update(research_experiment_id=experiment, source_protein_run_id=source)
        else:
            parsed, error = _simplified_submit_args(args)
            if error is not None:
                return error
            if not parsed or (parsed["target_server"], parsed["target_tool"]) != (target_server, target_tool):
                return ToolResult(title="异步任务", output="", error="目标与原始请求不一致，未提交任务。")
    from ..runtime.async_completion import normalize_continuation_policy

    context_extra = (
        context.extra
        if isinstance(getattr(context, "extra", None), dict)
        else {}
    )
    trace_context = (
        context_extra.get("tool_trace_context")
        if isinstance(context_extra.get("tool_trace_context"), dict)
        else {}
    )
    continuation_policy = normalize_continuation_policy(
        parsed.get("continuation_policy")
        or context_extra.get("async_continuation_policy"),
        workflow_owned=bool(str(trace_context.get("workflow_run_id") or "").strip()),
    )
    context_extra["async_continuation_policy"] = continuation_policy
    context.extra = context_extra

    allowed_servers = get_agent_allowed_routed_servers(context, (target_alias, target_tool))
    if allowed_servers is not None and target_server_key not in allowed_servers:
        allowed_text = ", ".join(sorted(allowed_servers)) if allowed_servers else "none"
        route_agents = agents_allowed_to_route_server(
            target_alias, _context_control_workdir(context), tool_name=target_tool,
        )
        preferred_delegate = route_agents[0] if route_agents else ""
        return ToolResult(
            title="submit_job",
            output="",
            error=(
                f"Agent '{getattr(context, 'agent', '')}' is not allowed to route MCP server "
                f"'{target_server}'. Allowed servers: {allowed_text}."
                + (
                    f" Delegate through one of: {', '.join(route_agents)}."
                    if route_agents
                    else ""
                )
            ),
            metadata={
                "validation": "target_server_not_allowed",
                "agent": getattr(context, "agent", ""),
                "target_server": target_server,
                "allowed_servers": sorted(allowed_servers),
                **build_permission_delegation_metadata(
                    allowed_agents=route_agents,
                    preferred_agent=preferred_delegate,
                    match_tokens=(target_server,),
                ),
                "retryable": False,
                "should_end_turn": False,
            },
        )

    # Check permission against the configured, user-visible alias FIRST. The
    # opaque immutable registry identity is never an extra routing permission.
    from .custom_targets import resolve as resolve_custom_target
    try:
        target_server = resolve_custom_target(target_server, context)
    except ValueError as exc:
        return ToolResult(title="输入文件传输", output=str(exc), error="custom_mcp_transfer_unavailable")

    tool_validation = await _validate_target_tool(
        target_server=target_server,
        target_tool=target_tool,
    )
    if tool_validation is not None:
        return tool_validation

    tool_args = dict(parsed.get("target_args") or {})
    experiment_id = parsed.get("research_experiment_id", "")
    source_run_id = parsed.get("source_protein_run_id", "")
    from .custom_targets import registered_target
    from .parameter_contract import submission_arguments
    try:
        registration = registered_target(context, target_server, target_tool)
        if not literal:
            tool_args = await submission_arguments(
                context, target_server, target_tool, tool_args, registration,
                from_alias=not bound and parsed["target_server"] != target_server, bound=bound,
                experiment=bool(experiment_id or source_run_id),
            )
    except ValueError as exc:
        return ToolResult(title="参数声明不可用", output="", error=str(exc))
    if experiment_id or source_run_id:
        from ..research.experiment_rounds import INVALID, prepare
        try:
            context = copy.copy(context)
            context.extra = dict(context.extra or {})
            tool_args = await prepare(context, (target_server, target_tool), experiment_id, source_run_id, tool_args)
        except (LookupError, ValueError, TypeError, RuntimeError, OSError) as exc:
            return ToolResult(title="实验运行", output="", error=str(exc) if isinstance(exc, ValueError) else INVALID,
                              metadata={"submission_state": "submission_not_sent", "retryable": False})
    from ._utils import _check_context_workspace_conflicts
    try:
        _check_context_workspace_conflicts(target_server, tool_args, context, tool_name=target_tool)
    except ValueError as exc:
        return ToolResult(title='MCP 参数归属', output='', error=str(exc),
                          metadata={'validation': 'runtime_context_conflict', 'retryable': False})
    user_message = ""
    from .dynamic_headers import snapshot
    try:
        snapshot(target_server, tool_args, context)
    except ValueError as exc:
        return ToolResult(title='MCP 调用上下文', output='', error=str(exc))
    if context and getattr(context, "extra", None):
        user_message = str(context.extra.get("user_message", "") or "")

    from .custom_targets import authorize_inputs
    if not experiment_id:
        try:
            if not await authorize_inputs(context, target_server, target_tool, tool_args):
                return ToolResult(title="输入文件传输", output="未获准读取输入文件，未上传或提交计算。", error="input_read_denied")
        except (OSError, ValueError) as exc:
            return ToolResult(title="输入文件传输", output="", error=str(exc))

    if experiment_id:
        from ..governance.biosafety import evaluate_tool_call
        safety = evaluate_tool_call(tool_name=f"mcp_{target_server}_{target_tool}", arguments=tool_args, context=context)
        if not safety.allowed:
            return ToolResult(title="实验运行", output="", error=safety.reason)

    prepared = dict(self=self, context=context, target_server=target_server, target_tool=target_tool,
                    target_server_key=target_server_key, tool_args=tool_args, user_message=user_message,
                    continuation_policy=continuation_policy)
    from .custom_targets import pinned_target, submission_guard_arguments
    if experiment_id:
        # Parallel proposals for the same preview get a single review, even before upload.
        key = {"revision": context._experiment_run.revision}
        guard = "experiment:" + target_server
        async with _turn_guard_submission_lock(context, guard, target_tool, key):
            previous = _get_turn_guard(context, guard, target_tool, key)
            if previous:
                return ToolResult(title="实验运行", output=previous["output"], metadata=previous["metadata"])
            result = await _submit_authorized_job(**prepared)
            if result.metadata.get("human_review_required"):
                _set_turn_guard(context, guard, target_tool,
                                {"output": result.output, "metadata": copy.deepcopy(result.metadata)}, key)
            return result
    if not pinned_target(context, target_server):
        return await _submit_authorized_job(**prepared)
    # Reuse the existing same-turn lock/cache, but key it BEFORE upload assigns
    # fresh Artifact IDs. This lock also covers parallel calls and review enqueue.
    stable_args = submission_guard_arguments(context, tool_args)
    from .dynamic_headers import fingerprint_arguments
    stable_args = fingerprint_arguments(target_server, stable_args, context, values_from=tool_args)
    guard_server = 'custom-input:' + target_server  # Separate from the post-upload guard key space.
    async with _turn_guard_submission_lock(context, guard_server, target_tool, stable_args):
        previous = _get_turn_guard(context, guard_server, target_tool, stable_args)
        if previous is not None:
            return ToolResult(title='异步请求已受理', output=previous['output'],
                              metadata={**previous['metadata'], 'route_mode': 'turn-guard-deduped'})
        result = await _submit_authorized_job(**prepared)
        if not result.error and (result.metadata.get('accepted_async') or result.metadata.get('human_review_required')
                                 or result.metadata.get('submit_proxy') == 'queued'):
            _set_turn_guard(context, guard_server, target_tool,
                            {'output': result.output, 'metadata': copy.deepcopy(result.metadata)}, stable_args)
        return result


async def _submit_authorized_job(self, context, target_server, target_tool, target_server_key,
                                 tool_args, user_message, continuation_policy):
    from .custom_targets import authorize_inputs

    binding = getattr(context, "_experiment_run", None)
    goal_review = None
    if callable((getattr(context, "extra", None) or {}).get("__goal_checkpoint__")):
        from ..session.manager import SessionManager
        from ..server.goal_mode import public_goal
        session = await SessionManager.get(context.session_id)
        goal = public_goal(session)
        origin = str((context.extra or {}).get("request_id") or "")
        if not goal or goal['status'] != 'running' or origin not in goal.get('run_ids', []):
            return ToolResult(title="目标计算申请", output="目标已暂停、结束或请求已过期，未提交计算。", error="goal_review_stale")
        if binding:
            selected = goal.get("experiment") or {}
            source = goal.get("research_round") or {}
            if ((selected and selected.get("experiment_id") != binding.experiment_id)
                    or (source and (source.get("experiment_id") != binding.experiment_id
                                    or source.get("source_run_id") != binding.source_id))):
                return ToolResult(title="实验运行", output="", error="目标关联的实验或来源与本次申请不一致，未提交。")
        invalid = await _validate_target_args_contract(target_server=target_server, target_tool=target_tool, tool_args=tool_args, context=context)
        if invalid is not None:
            return invalid
        from ..server.goal_research import input_revision, managed_computation
        goal_review = {"goal_id": goal['id'], "max_submissions": 1,
                       "input_revision": goal.get("round_input_revision") or input_revision(goal)}
        from ..presentation.research_result import version_for
        if goal.get("experiment") and (version := version_for(context, target_server, target_tool)):
            goal_review["tool_version"] = version
        bound = await asyncio.to_thread(managed_computation, session, goal, target_server, target_tool, tool_args)
        if bound:
            goal_review["research_execution"] = bound
            if bound.get("local_only"):
                return ToolResult(title="目标计算申请", output="当前研究计划仅可在课题内确认本地复核，未提交远程任务。",
                                  error="research_route_not_admitted",
                                  metadata={"submission_state": "submission_not_sent", "research_execution": bound})

    review_check = ({"requires_review": True, "reason": "目标模式计算申请：仅批准所列参数的一次提交；重跑或变更参数须重新审核，资源成本未知时请先核对。", "trigger": "goal_computation_request"} if goal_review else await _check_human_review_required(
        target_server_key,
        target_tool,
        tool_args,
        user_message,
        context=context,
        async_admission=True, routed_submission=True,
    ))
    if review_check.get("reason") == "check_unavailable":
        return ToolResult(title="无法验证人工审核", output="",
                          error="审核策略暂不可用，未上传文件，也未提交计算。请检查审核服务后再试。",
                          metadata={"submission_state": "submission_not_sent"})
    if binding:
        if not goal_review:
            invalid = await _validate_target_args_contract(
                target_server=target_server, target_tool=target_tool, tool_args=tool_args, context=context)
            if invalid is not None:
                return invalid
        review_check = {"requires_review": True, "trigger": "experiment_run",
                        "reason": "请核对本次实验关联和完整参数。批准仅用于这一次提交。"}
    review_decision = {
        "requires_review": bool(review_check.get("requires_review", False)),
        "reason": str(review_check.get("reason", "") or ""),
        "trigger": str(review_check.get("trigger", "") or ""),
        "check_type": str(review_check.get("check_type", "") or ""),
    }
    approved_override = review_check.get("approved_tool_args_override")
    if isinstance(approved_override, dict) and approved_override:
        tool_args = dict(approved_override)
        review_decision["approved_override_applied"] = True
    else:
        review_decision["approved_override_applied"] = False

    if review_decision['approved_override_applied'] and not await authorize_inputs(context, target_server, target_tool, tool_args):
        return ToolResult(title="输入文件传输", output="变更后的输入未获读取授权，未上传或提交。", error="input_read_denied")

    if review_check.get("requires_review", False):
        from .custom_targets import pinned_target
        from ._review import enqueue_human_review_issue
        from .personal_binding import async_entry
        from ..workspace.input_resources import prepare_input_file_contract
        if async_entry(target_server):
            await prepare_input_file_contract(target_server, target_tool, tool_args, context)

        review_issue = await enqueue_human_review_issue(
            server_name=target_server,
            tool_name=target_tool,
            args=tool_args,
            context=context,
            review_check=review_check,
            review_data_extra={
                "review_decision": review_decision,
                "proxy_source": "job_protocol_submit",
                **({**_context_workspace_claims(context), "experiment_run": binding.review()} if binding else {}),
                **({"custom_mcp_read_grants": getattr(context, '_custom_mcp_read_grants', []),
                    "custom_mcp_read_bindings": copy.deepcopy(getattr(context, '_custom_mcp_read_bindings', []))}
                   if getattr(context, '_custom_mcp_targets', {}).get(target_server) else {}),
                **({"input_reads": {
                    "grants": list(context._custom_mcp_read_grants),
                    "bindings": copy.deepcopy(context._custom_mcp_read_bindings),
                }} if getattr(context, "_custom_mcp_read_bindings", []) and not pinned_target(context, target_server) else {}),
                **({"goal_computation": goal_review} if goal_review else {}),
            },
        )
        if goal_review:
            from ..server.goal_computation import auto_approve_computation
            saved = SharedTracker.get_review(review_id=review_issue.get('id', ''), workdir=session.workdir)
            if saved and await auto_approve_computation(saved, session):
                return ToolResult(
                    title="目标计算申请已自动批准",
                    output="已按目标设置自动批准本次计算。系统将跟踪进度，结果返回后自动继续，无需重复提交。",
                    metadata={**review_issue, "status": "approved", "human_review_required": False,
                              "should_end_turn": True, "auto_approved": True},
                )
        return ToolResult(
            title=f"{target_server}.{target_tool}",
            output=(
                f"Human review required: {review_issue.get('identifier', 'created')} - "
                f"{review_check.get('reason', '需要人工确认')} "
                f"(trigger: {review_check.get('trigger', 'unknown')})"
            ),
            metadata={
                **review_issue,
                "human_review_required": True,
                "should_end_turn": True,
            },
        )

    from .artifact_boundary import prepare_mcp_artifact_arguments


    tool_args, lazy_artifact_uploads = await prepare_mcp_artifact_arguments(
        target_server,
        target_tool,
        tool_args,
        context,
    )
    from .custom_targets import pinned_target
    if pinned_target(context, target_server):
        context._custom_mcp_upload_bindings = {(target_server, target_tool): copy.deepcopy(lazy_artifact_uploads)}

    from ._symphony import validate_routed_request

    validation_error = validate_routed_request(
        server_name=target_server,
        tool_name=target_tool,
        normalized_args=tool_args,
        context=context,
    )
    if validation_error:
        return ToolResult(
            title=f"{target_server}.{target_tool}",
            output="",
            error=validation_error,
        )

    contract_error = await _validate_target_args_contract(
        target_server=target_server,
        target_tool=target_tool,
        tool_args=tool_args,
        context=context,
    )
    if contract_error is not None:
        return contract_error

    from .custom_targets import exact_fingerprint_arguments
    guard_args = exact_fingerprint_arguments(tool_args) if pinned_target(context, target_server) else tool_args
    from .dynamic_headers import fingerprint_arguments
    guard_args = fingerprint_arguments(target_server, guard_args, context, values_from=tool_args)
    async with _turn_guard_submission_lock(
        context,
        target_server,
        target_tool,
        guard_args,
    ):
        guarded = _get_turn_guard(
            context,
            target_server,
            target_tool,
            guard_args,
        )
        if guarded is not None:
            existing_identifier = str(
                guarded.get("symphony_identifier")
                or guarded.get("identifier")
                or "existing"
            )
            return ToolResult(
                title=f"{target_server}.{target_tool}",
                output=(
                    "Reused existing submission in same turn: "
                    f"{existing_identifier} (guarded)"
                ),
                metadata={"route_mode": "turn-guard-deduped", **guarded},
            )

        local_issue = await self._enqueue_symphony_local_issue(
            target_server=target_server,
            target_tool=target_tool,
            tool_args=tool_args,
            context=context,
        )
        if lazy_artifact_uploads:
            local_issue["lazy_artifact_uploads"] = lazy_artifact_uploads
        sym_identifier = str(local_issue.get("identifier", "") or "").strip()
        execution_channel = str(
            local_issue.get("execution_channel", "symphony") or "symphony"
        )
        _set_turn_guard(
            context,
            target_server,
            target_tool,
            {
                "symphony_identifier": sym_identifier,
                "status": local_issue.get("status", "queued"),
                "execution_channel": execution_channel,
            },
            guard_args,
        )

    await _register_async_completion_watcher(
        identifier=sym_identifier,
        submission_arguments=tool_args,
        target_server=target_server,
        target_tool=target_tool,
        context=context,
        protein_run=(
            dict(local_issue.get("protein_run") or {})
            if isinstance(local_issue.get("protein_run"), dict)
            else {}
        ),
        continuation_policy=continuation_policy,
    )

    if local_issue.get("status") == "deduped":
        duplicate_state = str(local_issue.get("duplicate_state", "")).strip().lower()
        duplicate_summary = str(local_issue.get("duplicate_result_summary", "")).strip()
        if duplicate_state in {"done", "closed"} and duplicate_summary:
            return ToolResult(
                title=f"{target_server}.{target_tool}",
                output=duplicate_summary,
                metadata={
                    "route_mode": f"{execution_channel}-deduped",
                    "submit_proxy": "queued",
                    **local_issue,
                },
            )
        return ToolResult(
            title=f"{target_server}.{target_tool}",
            output=(
                f"异步请求已由 {execution_channel} 队列受理；本地受理 ID: "
                f"{sym_identifier or 'existing'}（已去重）。"
                "该 LOCAL-* 编号不是目标 MCP 的 Job ID；后台执行器后续会通过 "
                "job-protocol 提交并记录真实 job_id。"
                "本轮不要调用 get_job_status/collect_job_result；请把本地受理 ID "
                "返回给用户，然后结束本轮或继续其他工作。"
            ),
            metadata={
                "route_mode": f"{execution_channel}-deduped",
                "accepted_async": True,
                "should_end_turn": _async_submit_should_end_turn(),
                "submit_proxy": "queued",
                **local_issue,
            },
        )

    return ToolResult(
        title=f"{target_server}.{target_tool}",
        output=(
            f"异步请求已由 {execution_channel} 队列受理；本地受理 ID: "
            f"{sym_identifier or 'created'}。"
            "该 LOCAL-* 编号不是目标 MCP 的 Job ID，也不表示目标 MCP 已经收到请求；"
            "后台执行器后续会通过 job-protocol 提交并记录真实 job_id。"
            f"队列刷新状态: {'已触发' if local_issue.get('refresh_triggered') else '等待刷新'}。"
            "本轮不要调用 get_job_status/collect_job_result；请把本地受理 ID "
            "返回给用户，然后结束本轮或继续其他工作。"
        ),
        metadata={
            "route_mode": f"{execution_channel}-queue",
            "accepted_async": True,
            "should_end_turn": _async_submit_should_end_turn(),
            "submit_proxy": "queued",
            **local_issue,
        },
    )


def _proxy_local_issue_job_query(
    self, args: dict, context: ToolContext
) -> Optional[ToolResult]:
    identifier = _extract_local_identifier_from_job_protocol_args(args)
    if not identifier:
        return None

    issue, checked_paths = _find_local_issue_for_job_query(identifier, context)
    if issue is None:
        return ToolResult(
            title=f"job-protocol-mcp.{self._tool_name}",
            output=(
                f"Async Symphony issue not found: {identifier}. "
                "Refresh the SharedTracker-backed local issue list. "
                f"Checked Tracker databases: {', '.join(checked_paths) or 'none'}"
            ),
            error="LOCAL issue not found",
        )

    state = str(issue.get("state", "")).strip()
    mapped = _map_issue_state_to_job_status(state)
    result_summary = str(issue.get("result_summary", "") or "").strip()
    error_summary = str(issue.get("error_summary", "") or "").strip()
    workspace = issue.get("workspace") if isinstance(issue.get("workspace"), dict) else {}
    job_ref = workspace.get("job_ref") if isinstance(workspace.get("job_ref"), dict) else {}
    artifacts = workspace.get("artifacts") if isinstance(workspace.get("artifacts"), list) else []
    orchestration = workspace.get("orchestration") if isinstance(workspace.get("orchestration"), dict) else {}
    tool_contract = workspace.get("tool_contract") if isinstance(workspace.get("tool_contract"), dict) else {}
    output_path = str(
        workspace.get("output_abs_path")
        or workspace.get("output_path")
        or workspace.get("output_root")
        or ""
    ).strip()
    payload = {
        "status": mapped,
        "job_id": identifier,
        "process_id": identifier,
        "real_job_id": str(job_ref.get("job_id", "") or ""),
        "real_process_id": str(job_ref.get("process_id", "") or ""),
        "job_ref": job_ref,
        "tracker": "symphony-local-issue",
        "tracker_status": str(issue.get("tracker_status", "") or "").strip(),
        "state": state,
        "identifier": identifier,
        "title": str(issue.get("title", "") or ""),
        "updated_at": str(issue.get("updated_at", "") or ""),
        "result_summary": result_summary,
        "output_path": output_path,
        "artifacts": artifacts,
        "can_continue": mapped == "completed",
        "orchestration": orchestration,
        "tool_contract": tool_contract,
    }
    if error_summary:
        payload["error_summary"] = error_summary

    if self._tool_name == "collect_job_result":
        if mapped != "completed":
            return ToolResult(
                title=f"job-protocol-mcp.{self._tool_name}",
                output=json.dumps(payload, ensure_ascii=False),
                error=None,
                metadata={"accepted_async": True, **payload},
            )
        if result_summary:
            return ToolResult(
                title=f"job-protocol-mcp.{self._tool_name}",
                output=result_summary,
                metadata={"accepted_async": True, **payload},
            )
        return ToolResult(
            title=f"job-protocol-mcp.{self._tool_name}",
            output=json.dumps(payload, ensure_ascii=False),
            metadata={"accepted_async": True, **payload},
        )

    return ToolResult(
        title=f"job-protocol-mcp.{self._tool_name}",
        output=json.dumps(payload, ensure_ascii=False),
        metadata={"accepted_async": True, **payload},
    )
