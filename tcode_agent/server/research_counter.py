"""A private, fixed-purpose, local Job Protocol target for a single approved check.

The client has no socket, command runner, file selector or model. The registered
target sees only a scoped archive reader, with no capability for other workspaces.
The API can propose this operation, but only the queue can hand it to the worker.
"""

from __future__ import annotations

import asyncio
import os
import time
from collections import Counter
from pathlib import Path

from .. import desktop_scope
from ..mcp import _proxy
from ..mcp._symphony import build_job_protocol_submit_input, persist_local_acceptance
from ..research import analysis_methods, question_inputs
from ..research.decision_store import Conflict, digest
from ..research.models import utc_now_iso
from ..runtime.shared_tracker import SharedTracker
from ..tools.base import ToolContext
from ..protocol.legacy_jobs import LOCAL_CHANNEL_SERVERS
from . import job_protocol

CHANNEL = "research"
SERVER = LOCAL_CHANNEL_SERVERS[CHANNEL]
TOOL = "group_prediction_counts"
CONTRACT = "prediction-counts/1"
LIMITS = {
    "runs": 1,
    "tool_calls": 1,
    "wall_seconds": 30,
    "max_rows": 40000,
    "input_bytes": 2 * question_inputs.MAX_BYTES,
    "output_bytes": 16384,
    "cost_micros": 0,
    "requests": 0,
    "tokens": 0,
    "remote_jobs": 0,
    "currency": "CNY",
    "pricing": "local_free",
}
DEFAULTS = {
    "compare": "exact",
    "missing": "reject",
    "duplicates": "reject",
    "group_by": "group",
}
NAMES = ("tenant_id", "user_id", "workspace_id")
_FREE_LIMITS = digest(LIMITS)


def free_limits(limits):
    # Distinguish bool from zero and a missing price from an explicit free tariff.
    return isinstance(limits, dict) and digest(limits) == _FREE_LIMITS == digest(LIMITS)


def arguments(spec, request_key):
    if "analysis" in spec:
        return {
            "request_key": request_key, "input_digest": spec["input_digest"],
            "forecast": spec["prediction"], "contract": analysis_methods.CONTRACT,
            "method": spec["analysis"]["method"], "program": spec["analysis"]["source_digest"],
            "environment": spec["analysis"]["environment_digest"], "plan": digest(spec["analysis"]),
            **analysis_methods.DEFAULTS,
        }
    return dict(
        request_key=request_key,
        input_digest=spec["input_digest"],
        forecast=spec["prediction"],
        contract=CONTRACT,
        **DEFAULTS,
    )


def method_name(spec):
    return analysis_methods.TOOL if "analysis" in spec else TOOL


def envelope(s, tool=TOOL):
    return dict(target_server=SERVER, target_tool=tool, **dict(zip(NAMES, s.scope)))


def context(s, session):
    return ToolContext(
        session_id=session["sid"],
        message_id=session["mid"],
        agent=session["agent"],
        abort=asyncio.Event(),
        extra=dict(
            **dict(zip(NAMES, s.scope)),
            workdir=str(s.workdir),
            control_workdir=str(s.workdir),
            async_continuation_policy="store_only",
        ),
    )


def local_policy(s, session, tool=TOOL):
    """The embedded target never becomes a generally available agent route.

    The default application can offer it without installing an MCP server.
    An explicit MCP policy must admit both broker and target. A malformed
    policy, custom agent or a named site cannot use the built-in default.
    """
    from ..agent.agents import BuiltinAgents
    from ..mcp.route_permissions import allows_submission, configured_routed_servers
    from .server_discovery import configured

    if configured():
        raise PermissionError("命名站点不开放本机研究计算")
    agent = session["agent"]
    path = BuiltinAgents._agent_mcp_config_path(str(s.workdir))
    if path is None and agent in {"build", "general"}:
        return digest([agent, SERVER, tool, "private-once/1"])
    policy = BuiltinAgents.get_agent_mcp_config(agent, str(s.workdir))
    if not isinstance(policy, dict):
        raise PermissionError("当前助手未获本机分组核对权限")
    routed = configured_routed_servers(policy, (SERVER, tool))
    if not allows_submission(policy) or (routed is not None and SERVER not in routed):
        raise PermissionError("当前助手未获本机分组核对权限")
    return digest([agent, SERVER, tool, policy])


async def check_review(s, session, payload):
    """Do not route a protected workbook check to an external review endpoint."""
    from ..mcp._utils import _context_workspace_claims
    from ..mcp.site_targets import current_catalog
    from ..runtime.async_resume import assert_submission_allowed

    if current_catalog() is not None:
        raise PermissionError("站点会话不能在普通课题后台提交计算")
    tool = analysis_methods.TOOL if payload["contract"] == analysis_methods.CONTRACT else TOOL
    assert_submission_allowed(SERVER, tool)
    ctx = context(s, session)
    if _context_workspace_claims(ctx) != dict(zip(NAMES, s.scope)):
        raise PermissionError("会话工作区与本次核对范围不一致")
    local_policy(s, session, tool)
    base = os.environ.get("TCODE_HUMAN_REVIEW_API_BASE", "").rstrip("/")
    local = os.environ.get(
        "TCODE_TRACKER_API_BASE"
        if os.environ.get("TCODE_DESKTOP_MANAGED") == "1"
        else "TCODE_WEB_SELF_BASE",
        "",
    ).rstrip("/")
    if base and base != local:
        raise PermissionError("仍待工具审核，请在原入口核对")
    review = await _proxy._check_human_review_required(
        SERVER, tool, payload, context=ctx, async_admission=True
    )
    if (
        review.get("reason") == "check_unavailable"
        or review.get("requires_review") is not False
        or review.get("approved_tool_args") not in (None, {}, payload)
    ):
        raise PermissionError("仍待工具审核，当前不会执行")


def _root(s):
    root = desktop_scope.checked(
        Path(s.workdir).resolve() / ".tcode" / "research-jobs" / digest(s.scope)[7:]
    )
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    for suffix in ("", "-journal", "-shm", "-wal"):
        path = desktop_scope.checked(root / ("tcode-jobs.sqlite3" + suffix))
        if path.exists() and (not path.is_file() or path.stat().st_nlink != 1):
            raise PermissionError("任务存储不可用")
    return root


def _execute(work, payload):
    """The registered MCP endpoint. No other caller holds this instance's admission capability."""
    from ..research.question_jobs import start_once

    if work is None or payload != arguments(work.spec, work.key):
        raise PermissionError("没有本次单次计算凭据")
    start_once(work)
    if "analysis" in work.spec:
        from ..research.analysis_receipts import execute

        return execute(work)
    start = time.monotonic()
    batches, version = question_inputs.load_rows(work.s, work.spec["inputs"])
    metrics = []
    for i, rows in enumerate(batches):
        all_rows = Counter(group for group, _, _ in rows)
        hits = Counter(
            group for group, actual, predicted in rows if actual == predicted
        )
        if len(all_rows) != 2:
            raise ValueError("分组不完整")
        metrics.extend(
            {"batch": i, "group": key, "total": total, "correct": hits[key]}
            for key, total in sorted(all_rows.items())
        )
    elapsed = time.monotonic() - start
    if elapsed >= LIMITS["wall_seconds"]:
        raise TimeoutError("已到核对时限")
    data = {
        "contract": CONTRACT,
        "request_key": work.key,
        "approved": work.binding,
        "owner": digest(work.s.scope),
        "inputs": payload["input_digest"],
        "label_version": version,
        "target_version": work.spec["target"]["version"],
        "metrics": metrics,
    }
    return {
        "artifact": data,
        "sha256": digest(data),
        "complete": True,
        "charge": {
            "pricing": LIMITS["pricing"],
            "currency": LIMITS["currency"],
            "cost_micros": 0,
            "tool_calls": 1,
            "elapsed_ms": round(elapsed * 1000),
            "rows": sum(map(len, batches)),
        },
    }


def _target(work, *, tool=TOOL):
    from fastmcp import FastMCP

    server = FastMCP(SERVER)

    if tool == analysis_methods.TOOL:
        @server.tool
        def check_prediction_method(
            request_key: str, input_digest: str, forecast: str, contract: str, method: str,
            program: str, environment: str, plan: str, compare: str, missing: str,
            duplicates: str, group_by: str,
        ) -> dict:
            """按已确认的方法核对冻结预测表。程序及环境仅接受本次批准的版本摘要。"""
            return _execute(work, {
                "request_key": request_key, "input_digest": input_digest, "forecast": forecast,
                "contract": contract, "method": method, "program": program,
                "environment": environment, "plan": plan, "compare": compare,
                "missing": missing, "duplicates": duplicates, "group_by": group_by,
            })
        return server

    @server.tool
    def group_prediction_counts(
        request_key: str,
        input_digest: str,
        forecast: str,
        contract: str,
        compare: str,
        missing: str,
        duplicates: str,
        group_by: str,
    ) -> dict:
        """按两份已批准且已冻结的文件，分别统计每组标签相同数和总数。"""
        return _execute(
            work,
            {
                "request_key": request_key,
                "input_digest": input_digest,
                "forecast": forecast,
                "contract": contract,
                "compare": compare,
                "missing": missing,
                "duplicates": duplicates,
                "group_by": group_by,
            },
        )

    return server


class CounterProtocol(job_protocol.JobProtocol):
    """Use the ordinary durable broker, scoped to one local registration. No network fallback."""

    def __init__(self, s, work, *, tool=None):
        super().__init__(_root(s))
        self.name = tool or (method_name(work.spec) if work else TOOL)
        if self.name not in (TOOL, analysis_methods.TOOL):
            raise PermissionError("当前工具不在已登记范围")
        self.contract, self.defaults = (
            (analysis_methods.CONTRACT, analysis_methods.DEFAULTS)
            if self.name == analysis_methods.TOOL else (CONTRACT, DEFAULTS)
        )
        self.store, self.work, self.endpoint = s, work, _target(work, tool=self.name)

    def target_client(self, target, context, **options):
        from fastmcp import Client

        if target["server"] != SERVER or context:
            raise PermissionError("不允许变更执行环境")
        return Client(self.endpoint, timeout=LIMITS["wall_seconds"])

    async def tool(self, data, *, submitting=False, entries=None):
        if any(data.get(k) != v for k, v in envelope(self.store, self.name).items()):
            raise PermissionError("不属于本课题的本地目标")
        target = {"server": SERVER, "execution": {"mode": "blocking"}}
        async with self.target_client(target, {}) as client:
            (method,) = await client.list_tools()
        if method.name != self.name:
            raise ValueError("未找到支持的核对工具")
        schema = dict(method.inputSchema, additionalProperties=False)
        tool = {
            "name": self.name,
            "inputSchema": schema,
            "files": [],
            "output": {"contract": "json"},
        }
        target["version"] = digest([tool, self.contract, self.defaults, LIMITS])[7:31]
        self.check_version(data, target, submitting)
        if submitting:
            if (
                not self.work
                or data["run_id"] != self.work.key
                or data.get("arguments") != arguments(self.work.spec, self.work.key)
                or data.get("timeout_seconds") != LIMITS["wall_seconds"]
                or data.get("target_version") != self.work.spec["target"]["version"]
            ):
                raise PermissionError("授权范围与提交不一致")
            self.work.fence()
        return target, tool

    async def describe(self, data):
        result = await super().describe(data)
        if result.get("ok"):
            result.update(output_contract=self.contract, defaults=self.defaults, limits=LIMITS)
        return result


async def call(broker, tool, data):
    from fastmcp import Client, FastMCP

    server = FastMCP("job-protocol-mcp")

    def require_worker():
        if not broker.work or broker.work.s.scope != broker.store.scope:
            raise PermissionError("仅限持有该任务凭据的本机工作进程")

    job_protocol.register_job_tools(server, broker, require_worker)
    async with Client(server, timeout=LIMITS["wall_seconds"] + 2) as client:
        response = await client.call_tool(tool, {"input": data})
        result = job_protocol._unwrap(response)
    # Observe the existing event, without sending a second request or doing any polling.
    if broker.tasks:
        await asyncio.gather(*tuple(broker.tasks.values()))
    return result


async def describe(s, session, payload):
    if not free_limits(LIMITS):
        raise Conflict("无法确认本机免费额度和执行上限")
    await check_review(s, session, payload)
    broker = CounterProtocol(s, None, tool=analysis_methods.TOOL if payload["contract"] == analysis_methods.CONTRACT else TOOL)
    result = await call(
        broker,
        "describe_target_tool",
        dict(**envelope(s, broker.name), arguments=payload, detail="compact", fields=[]),
    )
    if (
        not result.get("ok")
        or result.get("output_contract") != broker.contract
        or not free_limits(result.get("limits"))
        or result.get("defaults") != broker.defaults
        or not result.get("schema_hash")
        or not result.get("target_version")
        or result.get("validation", {}).get("valid") is not True
        or result.get("files") != []
        or set(result.get("required", ())) != set(payload)
    ):
        raise Conflict("当前工具、读写范围或费用无法确认")
    return {
        "server": SERVER,
        "tool": broker.name,
        "version": result["target_version"],
        "schema": result["schema_hash"],
        "output": result["output_contract"],
        "defaults": result["defaults"],
        "limits": result["limits"],
    }


async def enqueue(work):
    """A confirmed, single-use local capability, never an externally routable alias."""
    session = work.session()
    payload = arguments(work.spec, work.key)
    # describe repeats the owner, policy, no-replay, site and review checks.
    target = await describe(work.s, session, payload)
    if target != work.spec["target"]:
        raise Conflict("工具契约已变化")
    now, local = utc_now_iso(), work.local
    issue = SharedTracker.bind_workspace_owner(
        {
            "id": work.key,
            "identifier": local,
            "title": work.spec["title"],
            "description": "已确认的两批预测表",
            "tool_server": SERVER,
            "tool_name": method_name(work.spec),
            "tool_args": payload,
            "execution_channel": CHANNEL,
            "state": "Todo",
            "created_at": now,
            "updated_at": now,
            "fingerprint": digest([work.s.scope, work.key, work.binding]),
            "workspace": {"execution_channel": CHANNEL},
            "auto_resume_status": "skipped",
            "resume_data": {
                "session_id": session["sid"],
                "origin_request_id": work.key,
                "continuation_policy": "store_only",
                "target_server": SERVER,
                "target_tool": method_name(work.spec),
            },
            "metadata": {
                "research_check": {
                    "binding": work.binding,
                    "scope": digest(work.s.scope),
                }
            },
        },
        **dict(zip(NAMES, work.s.scope)),
    )
    receipt = {
        "id": work.key,
        "identifier": local,
        "acceptance_id": local,
        "execution_channel": CHANNEL,
        "status": "queued",
    }
    with work.admission():
        persist_local_acceptance(
            issue, str(work.s.workdir), receipt, work.on_acceptance
        )


async def submit(work):
    payload = arguments(work.spec, work.key)
    session = work.session()
    if await describe(work.s, session, payload) != work.spec["target"]:
        raise Conflict("工具版本已变化，原批准失效")
    data = build_job_protocol_submit_input(
        server_name=SERVER,
        tool_name=method_name(work.spec),
        tool_args=payload,
        context=context(work.s, session),
        issue_id=work.key,
        issue_identifier=work.local,
    )
    if any(data.get(k) != v for k, v in envelope(work.s, method_name(work.spec)).items()):
        raise Conflict("提交主体或工作区已变化")
    data.update(
        arguments=payload,
        target_version=work.spec["target"]["version"],
        timeout_seconds=LIMITS["wall_seconds"],
        retry_policy={"max_retries": 0},
        expected_artifacts=[],
        capabilities=["job:submit"],
    )
    data.pop("call_context", None)
    work.mark_sent()
    return await call(CounterProtocol(work.s, work), "submit_job", data)


async def lookup(work, *, cancel=False):
    """Read the original broker receipt. Never schedule an unknown submission to recover its ID."""
    broker = CounterProtocol(work.s, work)
    data = dict(**envelope(work.s, method_name(work.spec)), run_id=work.key)
    accepted = await call(broker, "lookup_job_submission", data)
    if not accepted.get("job_id"):
        return {"status": "unknown"}
    if accepted["job_id"] != broker.submission_id(data):
        raise Conflict("任务凭据不符")
    if accepted["status"] == "completed":
        return await call(broker, "collect_job_result", dict(**data, **accepted))
    if cancel and accepted["status"] == "queued":
        return await call(broker, "terminate_job", dict(**data, **accepted))
    return {k: v for k, v in accepted.items() if k != "job_token"}
