"""TCode's loopback-only Job Protocol for explicitly configured MCP targets."""

import asyncio
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import hmac
import ipaddress
from itertools import islice
import json
import os
from pathlib import Path
import re
import secrets
import socket
import sqlite3
import stat
import sys
import time
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator
from starlette.responses import JSONResponse

from ..artifact_transport import find_output_bundle
from ..mcp.dynamic_headers import context_schema, render, validate_rules
from ..runtime.output_budget import bounded_json_size
from ..workspace_lifecycle import workspace_lifecycle_for_owner
from .managed_job_protocol import LOCAL_TOKEN, WORKER_HEADER, WORKER_TOKEN, configured_async_targets, read_config

TERMINAL = {"completed", "failed", "cancelled", "timed_out"}
METHODS = ("submitTool", "statusTool", "resultTool")
OPTIONAL_METHODS = ("cancelTool", "lookupTool")
MAX_JOB_SECONDS = 30 * 86400
DEFAULT_BLOCKING_WAIT_SECONDS = 72 * 3600
MAX_APP_PAYLOAD_BYTES = 2_000_000
IDENTIFIER = re.compile(r"[A-Za-z0-9_.-]{1,128}")


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def _digest(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _file_contract(server, name, files):
    from types import SimpleNamespace
    from ..workspace.input_resources import pin_input_file_contract
    digest = hashlib.sha256(json.dumps({"files":files}, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]
    metadata = {"ok":True, "target_server":server, "target_tool":name, "files":files, "files_hash":digest}
    pin_input_file_contract(SimpleNamespace(), server, name, metadata)
    return metadata


def _schema(value):
    if not isinstance(value, dict) or value.get("type") != "object":
        raise ValueError("工具 Schema 必须声明对象")
    def check(node):
        if isinstance(node, dict):
            if node.keys() & {"$ref", "$dynamicRef", "$recursiveRef", "$id", "$schema"}:
                raise ValueError("工具 Schema 必须内联，不支持引用")
            for item in node.values():
                check(item)
        elif isinstance(node, list):
            for item in node:
                check(item)
    check(value)
    Draft202012Validator.check_schema(value)
    return value


def _constraint_message(error):
    """Explain simple presence choices without exposing values or schema text."""
    rule = error.validator
    if rule in ("anyOf", "oneOf") and 2 <= len(error.validator_value) <= 6:
        names = []
        for branch in error.validator_value:
            if not isinstance(branch, dict) or set(branch) != {"required"} or len(branch["required"]) != 1:
                break
            name, = branch["required"]
            if name not in error.schema.get("properties", {}) or not re.fullmatch(r"[\w-]{1,64}", name):
                break
            names.append(name)
        else:
            if len(names) == len(set(names)):
                choice = "只能提供其中一项" if rule == "oneOf" else "至少提供其中一项"
                return "、".join(names) + " " + choice
    return f"不符合 {rule} 约束"


def _errors(schema, arguments):
    errors = []
    for error in islice(Draft202012Validator(schema).iter_errors(arguments), 20):
        path = ".".join(map(str, error.absolute_path))
        if error.validator == "required" and isinstance(error.instance, dict):
            errors.extend({"field": ".".join(filter(None, (path, field))), "message": "缺少必填字段"}
                          for field in error.validator_value if field not in error.instance)
        else:
            errors.append({"field": path or "arguments", "message": _constraint_message(error)})
    return errors[:20]


def _literal(tool):
    return tool.get("inputSchema", {}).get("x-tcode-arguments") == "literal"


def _check_receipt(job, receipt, field, expected):
    # Existing providers may omit the echo. A conflicting echo never identifies
    # this job. Only check transport receipts, never keys inside a JSON result.
    if (field in receipt or _literal(job.get("tool") or {})) and receipt.get(field) != expected:
        raise ValueError("远端回执与当前任务不匹配，请核对原任务")


def _published_arguments(target, tool, arguments):
    if _literal(tool):
        return arguments
    schema = tool["inputSchema"]
    if (target.get("credential_binding") == target["server"]
            and isinstance(arguments, dict) and set(arguments) == {"input_config"}
            and "input_config" not in schema.get("properties", {})
            and isinstance(arguments["input_config"], dict)
            and _errors(schema, arguments) and not _errors(schema, arguments["input_config"])):
        # Read an old personal queue envelope only if the schema unambiguously
        # requires its contents. Never reinterpret a valid business object.
        return arguments["input_config"]
    return arguments


def _unwrap(result):
    if result.is_error:
        raise ValueError("远端 MCP 返回工具错误")
    if isinstance(result.structured_content, dict):
        return result.structured_content
    if isinstance(result.data, dict):
        return result.data
    for block in result.content:
        if getattr(block, "type", "") == "text":
            try:
                value = json.loads(block.text)
            except ValueError:
                continue
            if isinstance(value, dict):
                return value
    raise ValueError("远端任务工具必须返回 JSON 对象")


def _client_dependencies():
    """Import client dependencies without credentials, discovery or network activity."""
    from fastmcp import Client
    from fastmcp.client.transports import StreamableHttpTransport
    from ..mcp.manager_auto import MCPManager
    from ..mcp.personal_binding import personal_http_transport_options

    return Client, StreamableHttpTransport, MCPManager, personal_http_transport_options


def _client(target, context=None, timeout=20, *, station=False):
    if not station:
        from ..mcp.site_targets import standalone
        standalone(target.get('server'),target.get('url'))
    Client, StreamableHttpTransport, MCPManager, personal_http_transport_options = _client_dependencies()
    headers = MCPManager._resolve_header_environment(target.get("headers", {}))
    if target.get("token"):
        headers["Authorization"] = "Bearer " + target["token"]
    rules = validate_rules(target.get("dynamic_headers", {}), headers)
    supplied = context or {}
    if (not isinstance(supplied, dict) or set(supplied) - {"rules", "values", "target_version"}
            or (context is not None and supplied.get("rules", {}) != rules)):
        raise ValueError("异步调用上下文与已批准的 Header 规则不一致")
    if context is not None:
        headers.update(render(rules, supplied.get("values", {})))
    options = personal_http_transport_options(target)
    init_timeout = 20
    if station:
        import httpx
        import ssl
        from ..providers.site_transport import StationTransport, mcp_endpoint
        endpoint = urlsplit(target["url"])
        if endpoint.scheme == "https":
            from .compute.catalog import discovery_seconds
            # A shorter FastMCP handshake must not override the HTTPS discovery
            # window. Long-running tools still have a bounded initialization.
            init_timeout = min(timeout, discovery_seconds(target["url"]))

        def direct(**kw):
            if endpoint.scheme == "http":
                mcp_endpoint(target["url"])
                # No CA bundle I/O on loopback status checks.
                kw["verify"] = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            else:
                kw["transport"] = StationTransport(target["url"])
            return httpx.AsyncClient(**{**kw, "follow_redirects": False, "trust_env": False})

        options = {"httpx_client_factory": direct}
    transport = StreamableHttpTransport(target["url"], headers=headers, **options)
    return Client(transport, timeout=timeout, init_timeout=init_timeout)


async def read_async_declaration(client):
    """Read the same MCP resource for a personal or a site-owned service."""
    parts = await client.read_resource("tcode://async-target/v1")
    if len(parts) != 1 or len(getattr(parts[0], "text", "").encode()) > 262144:
        raise ValueError("服务未发布有效的异步声明")
    declaration = json.loads(parts[0].text)
    if not isinstance(declaration, dict) or declaration.get("version") != 1:
        raise ValueError("服务未发布受支持的异步声明")
    return declaration


def tool_descriptions(declaration):
    """Optional display data for known methods only. Never an execution input."""
    notes = declaration.get("toolDescriptions")
    if not isinstance(notes, dict):
        return {}
    result = {}
    for tool in declaration["tools"]:
        name = tool["name"]
        value = notes.get(name)
        if isinstance(value, str) and len(value) <= 240 and value.isprintable() and value.strip():
            result[name] = value.strip()
    return result


def _wire(data):
    if not isinstance(data, dict):
        raise ValueError("需要对象参数")
    return data


def _input(input, input_config, payload):
    supplied = [value for value in (input, input_config, payload) if value is not None]
    if len(supplied) != 1:
        raise ValueError("请只提供一种参数封装")
    return _wire(supplied[0])


class ComputeAccessDenied(ValueError):
    """The remote service answered the authorization probe but did not grant access."""


def _workspace_job_db(server_workdir):
    root = Path(server_workdir).resolve()
    path = root / ".tcode/job-protocol/tcode-jobs.sqlite3"
    if path.resolve() != path:
        raise RuntimeError("本机任务库路径异常")
    for suffix in ("", "-wal", "-shm", "-journal"):
        try:
            info = path.with_name(path.name + suffix).lstat()
        except FileNotFoundError:
            if not suffix:
                return None
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise RuntimeError("本机任务库文件异常")

    return path


def _workspace_job_rows(db, scope):
    return db.execute("""
            SELECT id, json_extract(data,'$.status') FROM jobs
            WHERE coalesce(json_extract(data,'$.managed'),0)=0
              AND json_array_length(data,'$.scope')=3
              AND json_extract(data,'$.scope[0]')=?
              AND json_extract(data,'$.scope[1]')=?
              AND json_extract(data,'$.scope[2]')=?
        """, scope).fetchall()


def workspace_jobs_idle(server_workdir, context):
    path = _workspace_job_db(server_workdir)
    if path is None:
        return True
    scope = (context.tenant_id, context.user_id, context.workspace_id)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        return all(status in TERMINAL for _, status in _workspace_job_rows(db, scope))


def retire_workspace_jobs(server_workdir, context):
    """Retire completed local receipts at permanent purge, never on ordinary delete.

    The station gateway owns its own rows in this DB. Keep only the opaque
    idempotency key for ordinary jobs so delayed saves/retries cannot revive them.
    """
    root = Path(server_workdir).resolve()
    path = _workspace_job_db(root)
    if path is None:
        return 0
    scope = (context.tenant_id, context.user_id, context.workspace_id)
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=5)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        state = workspace_lifecycle_for_owner(root, scope)
        if not all(scope) or not state or state["status"] != "purging":
            raise RuntimeError("工作区未进入永久删除流程")
        rows = _workspace_job_rows(db, scope)
        if any(status not in TERMINAL for _, status in rows):
            raise RuntimeError("仍有本机任务尚未确认结束，请核实任务状态后重试")
        db.executemany("UPDATE jobs SET data=? WHERE id=?", (('{"purged":true}', key) for key, _ in rows))
        return len(rows)


class JobProtocol:
    def __init__(self, root, config_paths=()):
        self.path = root / "tcode-jobs.sqlite3"
        self.config_paths = config_paths
        self.tasks = {}
        self.operations = {}
        with self.db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, data TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS targets (id TEXT, version TEXT, active INTEGER, data TEXT, PRIMARY KEY(id, version))")

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            os.chmod(self.path, 0o600)
            with db:
                yield db

    def configured_entries(self):
        targets = {}
        for path in self.config_paths:
            for name, entry in read_config(path).items():
                targets.setdefault(name, entry)
        return targets

    def personal_target(self, target, *, pin=False):
        """Resolve a desktop-owned connection in memory, never into the job store."""
        if "credential_binding" not in target:
            return target
        from .desktop_config import personal_mcp_url, remote_services_paused
        from ..mcp.manager_auto import MCPManager

        binding = target["credential_binding"]
        owner = str(target.get("owner") or "").split("/")
        if (os.environ.get("TCODE_DESKTOP_MANAGED") != "1" or remote_services_paused()
                or not isinstance(binding, str) or not IDENTIFIER.fullmatch(binding)
                or _wire(target.get("execution", {})).get("mode") != "remote-job"
                or target.keys() & {"token", "headers", "dynamic_headers"}):
            raise ValueError("个人文件绑定仅可用于已授权的桌面异步目标")
        entry = self.configured_entries().get(binding)
        url = target.get("url", "")
        if (not isinstance(entry, dict) or not entry.get("enabled", True) or len(owner) != 2
                or not all(owner) or entry.get("personal_artifact_owner") != owner
                or not entry.get("personal_artifact_id") or url != entry.get("url")
                or not personal_mcp_url(entry)
                or not url.rstrip("/").endswith("/mcp")):
            raise ValueError("目标与当前账号的文件绑定不匹配")
        headers = MCPManager._resolve_header_environment(entry.get("headers") or {})
        tokens = [value for key, value in headers.items() if key.lower() == "authorization"]
        if len(tokens) != 1 or not re.fullmatch(r"Bearer [!-~]{1,512}", tokens[0], re.I):
            raise ValueError("个人文件令牌不可用")
        fingerprint = _digest([binding, owner, url.rstrip("/") if target.get("server") == binding else url,
                               entry["personal_artifact_id"], tokens[0]])
        if pin:
            return {**target, "credential_fingerprint": fingerprint}
        if not hmac.compare_digest(str(target.get("credential_fingerprint") or ""), fingerprint):
            raise ValueError("获批的文件连接已变化，不能用新连接提交或恢复原任务")
        return {**target, "headers": {"Authorization": tokens[0]}, "personal_artifact_id": entry["personal_artifact_id"]}

    def target_client(self, target, context=None, timeout=20):
        return _client(self.personal_target(target), context, timeout)

    def published_entries(self, entries=None):
        from ..plugins.async_targets import reserved_name

        if os.environ.get("TCODE_DESKTOP_MANAGED") != "1":
            return {}
        entries = self.configured_entries() if entries is None else entries
        return {name: entry for name, entry in entries.items()
                if IDENTIFIER.fullmatch(name) and name != "job-protocol-mcp" and not reserved_name(name)
                and isinstance(entry, dict) and entry.get("enabled", True) and entry.get("personal_artifact_id")
                and entry.get("invocation_mode") == "async" and not entry.get("file_transfer")}

    async def published_target(self, name, entry, scope):
        target = self.personal_target({"server":name, "owner":"/".join(scope[:2]), "url":entry["url"],
                    "credential_binding":name, "execution":{"mode":"remote-job"}}, pin=True)
        async with self.target_client(target) as client:
            declaration = await read_async_declaration(client)
            if "computeCredential" in declaration:
                if declaration["computeCredential"] != "account":
                    raise ValueError("服务声明了不支持的计算授权方式，请服务提供者更新异步接口")
                parts = await client.read_resource("tcode://async-target/authorization")
                answer = json.loads(parts[0].text) if len(parts) == 1 else None
                if not isinstance(answer, dict) or type(answer.get("authorized")) is not bool:
                    raise ValueError("服务端未返回有效的计算授权状态")
                if not answer["authorized"]:
                    raise ComputeAccessDenied("服务端未授权当前账号提交计算")
                target["account_compute"] = True
            available = {t.name for t in await client.list_tools()}
        execution = _wire(declaration.get("execution"))
        if (execution.get("mode") != "remote-job" or execution.keys() - {"mode", *METHODS, *OPTIONAL_METHODS}
                or not all(isinstance(execution.get(k), str) and execution[k] in available
                           for k in (*METHODS, *(k for k in OPTIONAL_METHODS if k in execution)))):
            raise ValueError("异步声明与远端工具不匹配")
        tools = declaration.get("tools")
        if not isinstance(tools, list) or not 1 <= len(tools) <= 100:
            raise ValueError("异步工具声明无效")
        names = set()
        for tool in tools:
            tool = _wire(tool)
            n = tool.get("name", "")
            if not isinstance(n, str) or not IDENTIFIER.fullmatch(n) or n in names:
                raise ValueError("异步工具名称无效")
            names.add(n)
            _schema(tool.get("inputSchema"))
            if _literal(tool):
                if "files" not in tool:
                    raise ValueError("标准异步工具须声明文件字段，无文件时请明确声明空列表")
                from .compute.catalog import business_fields, Rejected
                try:
                    business_fields(tool["inputSchema"])
                except Rejected:
                    raise ValueError("标准异步工具含保留参数") from None
            if _wire(tool.get("output")).get("contract") not in {"json","artifact-bundle-v1"}:
                raise ValueError("异步工具输出契约无效")
            _file_contract(name, n, tool.get("files", []))
        target.update(execution=execution, tools=tools)
        target["version"] = _digest(target)[:24]
        if descriptions := tool_descriptions(declaration):
            target["tool_descriptions"] = descriptions
        return target

    def static_targets(self, entries=None):
        from .desktop_config import remote_url
        entries = self.configured_entries() if entries is None else entries
        return {name: {**entry, "server": name, "version": _digest(entry)[:24], "execution": {"mode": "blocking"}}
                for name, entry in configured_async_targets(entries).items()
                if IDENTIFIER.fullmatch(name) and not entry.get("file_transfer") and not entry.get("personal_artifact_id")
                and entry.get("transport", "streamable-http") == "streamable-http"
                and remote_url(entry.get("url", ""), allow_loopback=True)}

    def configured_targets(self):
        entries = self.configured_entries()
        return {**self.static_targets(entries), **self.published_entries(entries)}

    @staticmethod
    def scope(data):
        return [str(data.get(key) or "") for key in ("tenant_id", "user_id", "workspace_id")]

    def registration(self, name, version=""):
        with self.db() as db:
            row = (db.execute("SELECT data FROM targets WHERE id=? AND version=?", (name, version)).fetchone()
                   if version else db.execute("SELECT data FROM targets WHERE id=? AND active=1", (name,)).fetchone())
        return json.loads(row[0]) if row else None

    def active(self):
        with self.db() as db:
            return [json.loads(row[0]) for row in db.execute("SELECT data FROM targets WHERE active=1")]

    @staticmethod
    def public(target):
        return {key: target[key] for key in ("server", "owner", "plugin", "version", "execution", "tools", "dynamic_headers") if key in target}

    async def check_target(self, name, target):
        from .desktop_config import remote_url
        if (not re.fullmatch(r"plugin-[a-f0-9]{32}", name) or target.get("server") != name
                or not isinstance(target.get("owner"), str) or target["owner"].count("/") != 1
                or not all(target["owner"].split("/")) or not target.get("plugin")
                or target.get("transport", "streamable-http") != "streamable-http"
                or not remote_url(target.get("url", ""), allow_loopback=True)):
            raise ValueError("目标注册信息无效")
        execution = _wire(target.get("execution"))
        mode = execution.get("mode")
        if mode not in {"remote-job", "blocking"}:
            raise ValueError("不支持的执行方式")
        methods = ([execution.get(key, "") for key in METHODS]
                   + [execution[key] for key in OPTIONAL_METHODS if key in execution]
                   if mode == "remote-job" else [])
        tools = target.get("tools")
        if not isinstance(tools, list) or not 1 <= len(tools) <= 100:
            raise ValueError("目标必须声明 1 至 100 个工具")
        names = set()
        for tool in tools:
            tool = _wire(tool)
            tool_name = tool.get("name", "")
            if not isinstance(tool_name, str) or not IDENTIFIER.fullmatch(tool_name) or tool_name in names:
                raise ValueError("工具名称无效或重复")
            names.add(tool_name)
            _schema(tool.get("inputSchema"))
            if tool.get("argumentStyle", "flat") not in {"flat", "input_config"}:
                raise ValueError("工具参数封装方式无效")
            if _wire(tool.get("output")).get("contract") not in {"json", "artifact-bundle-v1"}:
                raise ValueError("不支持的工具结果契约")
            for field in tool.get("files", []):
                if (not isinstance(field, dict) or not str(field.get("pointer", "")).startswith("/")
                        or field.get("kind") not in {"file", "directory", "file_or_directory"} or field.get("transport") != "artifact"):
                    raise ValueError("文件字段只允许已声明的 Artifact 引用")
        if not all(isinstance(method, str) and IDENTIFIER.fullmatch(method) for method in methods):
            raise ValueError("远端异步任务方法无效")
        async with self.target_client(target) as client:
            available = {item.name: item.inputSchema for item in await client.list_tools()}
        if (set(methods) if methods else names) - available.keys():
            raise ValueError("远端 MCP 缺少声明的工具")
        for tool in tools:
            if mode == "blocking":
                actual = available[tool["name"]]
                if tool.get("argumentStyle") == "input_config":
                    actual = actual.get("properties", {}).get("input_config")
                if actual != tool["inputSchema"]:
                    raise ValueError("远端工具 Schema 与已声明契约不一致")
        return {"ok": True, "mode": mode, "tools": sorted(set(methods) or names), "resumable": bool(methods)}

    async def tool(self, data, *, submitting=False, entries=None):
        server, name = data.get("target_server") or data.get("server"), data.get("target_tool") or data.get("tool")
        if not isinstance(server, str) or not isinstance(name, str):
            raise ValueError("缺少计算目标或工具")
        from ..mcp.site_targets import standalone
        standalone(server)
        from ..plugins.async_targets import reserved_name
        active = self.registration(server) if reserved_name(server) else None
        if active:
            scope = self.scope(data)
            if not all(scope[:2]) or active["owner"] != "/".join(scope[:2]) or active["server"] != server:
                raise ValueError("目标未启用或不属于当前用户")
            target = active
            tool = next((item for item in target["tools"] if item["name"] == name), None)
        elif reserved_name(server):
            raise ValueError("目标未启用或不属于当前用户")
        else:
            entries = self.configured_entries() if entries is None else entries
            published = self.published_entries(entries).get(server)
            if published:
                target = await self.published_target(server, published, self.scope(data))
                descriptions = target.pop("tool_descriptions", {})
                tool = next((t for t in target["tools"] if t["name"] == name), None)
                if tool and _literal(tool):
                    # A new sibling, removal or reordering must not invalidate
                    # this method's approval. Retain its full connection binding.
                    target = {k: v for k, v in target.items() if k != "version"}
                    target["tools"] = [tool]
                    target["version"] = _digest(target)[:24]
                if tool and not submitting and name in descriptions:
                    tool = {**tool, "description": descriptions[name]}
            elif target := self.static_targets(entries).get(server):
                from ..mcp.personal_binding import allows_owner
                if not allows_owner(target, *self.scope(data)[:2]):
                    raise ValueError("目标不属于当前用户或租户")
                self.check_version(data, target, submitting)
                async with _client(target) as client:
                    tools = await client.list_tools()
                found = next((item for item in tools if item.name == name), None)
                tool = ({"name": name, "inputSchema": _schema(found.inputSchema),
                         "output": {"contract": "json"}} if found else None)
            else:
                tool = None
        if not target or not tool:
            raise ValueError("内置网关未注册此工具；旧领域工具请使用原外部 Job Protocol")
        self.check_version(data, target, submitting)
        return target, tool

    @staticmethod
    def check_version(data, target, submitting):
        version = data.get("target_version")
        context_version = _wire(data.get("call_context", {})).get("target_version")
        if ((submitting or version is not None) and version != target["version"]
                or context_version and context_version != target["version"]):
            raise ValueError("异步目标版本已变化或未固定；未发送任务，请重新确认")

    async def describe(self, data):
        from ..mcp.personal_binding import allows_owner
        if not (data.get("target_server") or data.get("server")):
            principal = self.scope(data)[:2]
            owner = "/".join(principal)
            entries = self.configured_targets()
            return {"ok": True, "plugin_targets": [self.public(t) for t in self.active() if t["owner"] == owner],
                    "configured_servers": sorted(name for name, entry in entries.items() if allows_owner(entry, *principal))}
        try:
            entries = None
            if not (data.get("target_tool") or data.get("tool")) and data.get("detail") != "connection":
                return {"ok": False, "message": "缺少 target_tool。先用 target_server 和 detail=connection 查询 tool_names，再指定工具查看契约。"}
            if data.get("detail") == "connection" and not (data.get("target_tool") or data.get("tool")):
                entries = self.configured_entries()
                server = data.get("target_server") or data.get("server")
                entry = self.published_entries(entries).get(server)
                if entry:
                    target = await self.published_target(server, entry, self.scope(data))
                    result = {"ok": True, "tools": len(target["tools"]), "target_version": target["version"],
                              "tool_names": [tool["name"] for tool in target["tools"]],
                              **({"compute_authorized": True} if target.get("account_compute") else {})}
                    if "tool_descriptions" in target:
                        result["tool_descriptions"] = target["tool_descriptions"]
                    return result
                target = self.static_targets(entries).get(server)
                if target and allows_owner(target, *self.scope(data)[:2]):
                    from ..mcp.apps import tool_is_visible_to_model
                    async with _client(target) as client:
                        names = [tool.name for tool in await client.list_tools()
                                 if tool_is_visible_to_model(getattr(tool, "meta", None))]
                    return {"ok": True, "tools": len(names), "tool_names": names, "target_version": target["version"]}
            target, tool = await self.tool(data, entries=entries)
            schema = tool["inputSchema"]
            arguments = data.get("arguments")
            errors = _errors(schema, _published_arguments(target, tool, arguments)) if arguments is not None else []
            result = {"ok": True, "target_server": target["server"], "target_tool": tool["name"],
                      "schema_hash": _digest(schema), "call_context_supported": True,
                      "target_version": target["version"],
                      "required": schema.get("required", []), "validation": {"valid": not errors, "errors": errors}}
            if data.get("detail") == "full":
                result["input_schema"] = schema
            if isinstance(tool.get("description"), str) and tool["description"].isprintable():
                result["description"] = tool["description"][:240]
            if "files" in tool or "credential_binding" in target:
                # Site-managed entries already require an explicit list at admission. Legacy
                # personal connections have historically omitted files for JSON-only tools.
                files = tool["files"] if "files" in tool else []
                result.update(_file_contract(target["server"], tool["name"], files))
            if "credential_binding" in target:
                result["binding_fingerprint"] = target["credential_fingerprint"]
                if _literal(tool):
                    result["literal_arguments"] = True
            rules = target.get("dynamic_headers")
            if rules:
                result["call_context_schema"] = context_schema(rules)
            fields = data.get("fields")
            if isinstance(fields, list):
                result["fields"] = {key: value for key, value in schema.get("properties", {}).items() if key in fields}
            return result
        except ComputeAccessDenied as exc:
            return {"ok": False, "code": "compute_not_authorized", "message": str(exc)}
        except ValueError as exc:
            return {"ok": False, "message": str(exc)}

    def load(self, db, job_id):
        row = db.execute("SELECT data FROM jobs WHERE id=?", (job_id,)).fetchone()
        job = json.loads(row[0]) if row else None
        if job and job.get("purged"):
            raise ValueError("任务所属工作区已永久删除")
        if job and job.get("managed"):
            raise ValueError("本站受管任务请使用站点任务接口")
        return job

    def save(self, db, job):
        if job.get("managed") or job.get("purged") or not db.execute(
            "INSERT INTO jobs(id,data) VALUES (?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data "
            "WHERE coalesce(json_extract(jobs.data,'$.managed'),0)=0 "
            "AND coalesce(json_extract(jobs.data,'$.purged'),0)=0", (job["job_id"], _json(job))
        ).rowcount:
            raise ValueError("站点任务或已清理的任务不能由普通连接改写")

    @staticmethod
    def receipt(job):
        # The built-in broker is always local. Its target need not be. Preserve
        # the original location without publishing a URL, credential or target config.
        target = job.get("target") or {}
        remote = {}
        if target.get("url"):
            host = urlsplit(target["url"]).hostname
            try:
                local = ipaddress.ip_address(host).is_loopback
            except ValueError:
                local = host in {"localhost", "localhost."}
            remote["execution_location"] = "local" if local else "external"
        return {**{key: job[key] for key in ("job_id", "process_id", "status", "submitted_at")},
                **remote,
                **({"remote_job_id":job["remote_id"]} if job.get("remote_id") else {})}

    def submission_id(self, data):
        run_id = data.get("run_id")
        if not isinstance(run_id, str) or not IDENTIFIER.fullmatch(run_id) or "command" in data:
            raise ValueError("需要稳定的 run_id；内置网关不执行宿主命令")
        return "tcode-job-" + _digest([self.scope(data), run_id])[:32]

    def lookup_submission(self, data):
        with self.db() as db:
            job = self.load(db, self.submission_id(data))
        if not job or job.get("managed"):
            return {"submission_state": "unknown"}
        return {**self.receipt(job), "job_token": job["job_token"]}

    async def submit(self, data):
        scope = self.scope(data)
        job_id = self.submission_id(data)
        arguments = _wire(data.get("arguments", {}))
        context = _wire(data.get("call_context", {}))
        digest = _digest([data.get("target_server"), data.get("target_tool"), arguments, context, data.get("target_version")])

        def existing(db):
            job = self.load(db, job_id)
            # Recheck under the same write lock as retirement, after tool
            # discovery. A delayed first submission may have no row to retire.
            workspace = data.get("workspace")
            if isinstance(workspace, dict) and workspace.get("job_protocol_backend") == "tcode-local" and all(scope):
                # managed_job_protocol stores this broker in <runtime>/.tcode/job-protocol.
                state = workspace_lifecycle_for_owner(self.path.absolute().parents[2], tuple(scope))
                generation = workspace.get("workspace_generation", 1)
                if (not state or state["status"] != "active" or type(generation) is not int
                        or generation != state["generation"]):
                    raise ValueError("工作区已失效，请重新打开后提交")
            if job and (job.get("managed") or job["digest"] != digest):
                raise ValueError("同一任务标识不可改动获批参数")
            return job

        with self.db() as db:
            job = existing(db)
        if not job:
            target, tool = await self.tool(data, submitting=True)
            arguments = _published_arguments(target, tool, arguments)
            errors = _errors(tool["inputSchema"], arguments)
            if errors:
                raise ValueError("工具参数未通过契约校验: " + _json(errors))
            self.target_client(target, context)  # Check frozen context before any outbound execution.
            timeout = data.get("timeout_seconds") or 0
            if type(timeout) not in {int, float} or not 0 <= timeout <= MAX_JOB_SECONDS:
                raise ValueError("无效的任务超时设置")
            with self.db() as db:
                db.execute("BEGIN IMMEDIATE")
                job = existing(db)
                if not job:
                    job = {"job_id": job_id, "process_id": job_id, "job_token": secrets.token_urlsafe(32),
                           "submitted_at": datetime.now(timezone.utc).isoformat(), "status": "queued",
                           "scope": scope, "digest": digest, "target": target, "tool": tool,
                           "arguments": arguments, "context": context, "timeout": timeout,
                           "call_timeout": (20 if target["execution"]["mode"] == "remote-job"
                                            else timeout or DEFAULT_BLOCKING_WAIT_SECONDS),
                           "deadline": time.time() + timeout if timeout else None}
                    self.save(db, job)
        self.schedule(job)
        return {**self.receipt(job), "job_token": job["job_token"]}

    def schedule(self, job):
        identifier = job["job_id"]
        if job["status"] == "queued" and identifier not in self.tasks:
            task = asyncio.create_task(self.dispatch(identifier))
            self.tasks[identifier] = task
            task.add_done_callback(lambda done: self.tasks.pop(identifier, None))

    async def dispatch(self, identifier):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            job = self.load(db, identifier)
            if job.get("managed") or job["status"] != "queued":
                return
            job["status"] = "running"
            self.save(db, job)
        target, tool, args = job["target"], job["tool"], job["arguments"]
        execution = target["execution"]
        sent = False
        persisted = False
        try:
            timeout = job["timeout"]
            if job["deadline"] and job["deadline"] <= time.time():
                job.update(status="timed_out", error="发送前已超过任务期限")
            elif "compute_credential" in target:
                job.update(status="failed", error="已停用原任务绑定的计算授权方式，尚未发送任务")
            else:
                call_timeout = job.get("call_timeout", 20 if execution["mode"] == "remote-job" else timeout or 20)
                async with self.target_client(target, job["context"], timeout=call_timeout) as client:
                    if job["deadline"] and job["deadline"] <= time.time():
                        job.update(status="timed_out", error="发送前已超过任务期限")
                    else:
                        sent = True
                        await self._dispatch(client, job, tool, args, execution)
                        # Persist the receipt before session teardown can fail or be cancelled.
                        with self.db() as db:
                            self.save(db, job)
                        persisted = True
        except Exception:
            # A disconnect after sending is not proof of failure. Never resend.
            if not sent:
                job.update(status="failed", error="远端连接失败，尚未发送任务")
        if not persisted:
            with self.db() as db:
                self.save(db, job)

    async def _dispatch(self, client, job, tool, args, execution):
        if execution["mode"] == "remote-job":
            result = _unwrap(await client.call_tool(execution["submitTool"],
                {"request_id": job["job_id"], "tool": tool["name"], "arguments": args}, raise_on_error=False))
            if "request_id" in result and result["request_id"] != job["job_id"]:
                raise ValueError("远端受理回执与当前请求不匹配")
            remote_id = result.get("job_id")
            if not self.valid_remote_id(remote_id):
                raise ValueError("远端未返回有效任务标识")
            job["remote_id"] = remote_id
        else:
            payload = {"input_config": args} if tool.get("argumentStyle") == "input_config" else args
            result = await client.call_tool(tool["name"], payload, raise_on_error=False)
            if result.is_error:
                job.update(status="failed", error="远端 MCP 返回工具错误")
            else:
                job.update(status="completed", result=result.structured_content or result.data or
                           {"content": [block.model_dump(mode="json") for block in result.content]})
                await self.capture_app(client, job, tool["name"], result)

    @staticmethod
    async def capture_app(client, job, tool_name, result):
        from .job_apps import discover
        app = await discover(client, tool_name)
        if not app:
            return
        content = []
        payload = {"content": content, "structuredContent": result.structured_content or {}, "_meta": result.meta or {}}
        try:
            size = bounded_json_size(payload, max_bytes=MAX_APP_PAYLOAD_BYTES)
            if size is None:
                return
            remaining = MAX_APP_PAYLOAD_BYTES - size
            for block in result.content:
                item = block.model_dump(mode="json", by_alias=True)
                # The empty array's brackets were counted above. Later entries also need ", ".
                separator = 2 if content else 0
                size = bounded_json_size(item, max_bytes=remaining - separator)
                if size is None:
                    return
                remaining -= size + separator
                content.append(item)
        except (TypeError, ValueError, RecursionError):
            return  # Optional UI metadata must never invalidate a successful result.
        job.update(result_app=app, app_payload=payload)

    @staticmethod
    def valid_remote_id(value):
        return isinstance(value, str) and bool(value.strip()) and len(value) <= 1024

    def authorized_job(self, data):
        identifier = data.get("job_id")
        with self.db() as db:
            job = self.load(db, identifier) if isinstance(identifier, str) else None
        token = data.get("job_token")
        if (not job or job.get("managed") or not isinstance(token, str) or not hmac.compare_digest(token.encode(), job["job_token"].encode())
                or data.get("process_id") not in (None, "", job["process_id"])
                or any(value and value != expected for value, expected in zip(self.scope(data), job["scope"]))):
            raise ValueError("任务不存在或凭据不匹配")
        return job

    async def query(self, data, action):
        job = self.authorized_job(data)
        identifier = job["job_id"]
        # Serialize queries/cancellation for one job, not unrelated jobs. This
        # avoids duplicate collection and racing terminal receipts.
        operation = self.operations.get(identifier)
        if operation is None:
            lock, count = asyncio.Lock(), 0
        else:
            lock, count = operation
            job = None  # Refresh after waiting for the preceding operation to commit.
        self.operations[identifier] = lock, count + 1
        try:
            async with lock:
                if job is None:
                    job = self.authorized_job(data)
                return await self._query(job, action)
        finally:
            _, count = self.operations[identifier]
            if count == 1:
                self.operations.pop(identifier)
            else:
                self.operations[identifier] = lock, count - 1

    async def _query(self, job, action):
        identifier = job["job_id"]
        execution = job["target"]["execution"]
        if job["status"] == "queued":
            if action == "cancel":
                job["status"] = "cancelled"
                with self.db() as db:
                    self.save(db, job)
                return {**self.receipt(job), "terminated": True}
            self.schedule(job)
        if action == "cancel" and job["status"] in TERMINAL:
            return {**self.receipt(job), "terminated": False, "reason": "already_finished"}
        orphaned = job["status"] == "running" and not job.get("remote_id") and identifier not in self.tasks
        if orphaned and execution["mode"] == "remote-job" and execution.get("lookupTool"):
            # Read-only receipt recovery. Never replay a third-party submit.
            async with self.target_client(job["target"], job["context"]) as client:
                receipt = _unwrap(await client.call_tool(execution["lookupTool"],
                    {"request_id": identifier}, raise_on_error=False))
                _check_receipt(job, receipt, "request_id", identifier)
                if self.valid_remote_id(receipt.get("job_id")):
                    job["remote_id"] = receipt["job_id"]
                    with self.db() as db:
                        self.save(db, job)
        if job.get("remote_id") and (job["status"] not in TERMINAL or action == "result" and "result" not in job):
            async with self.target_client(job["target"], job["context"]) as client:
                args = {"job_id": job["remote_id"]}
                expired = job["deadline"] and time.time() >= job["deadline"]
                if action == "cancel" and not execution.get("cancelTool"):
                    raise ValueError("此远端服务未提供取消接口")
                cancel = bool(execution.get("cancelTool") and
                              (action == "cancel" or expired and job["status"] not in TERMINAL))
                method = execution["cancelTool"] if cancel else execution["statusTool"]
                result = _unwrap(await client.call_tool(method, args, raise_on_error=False))
                _check_receipt(job, result, "job_id", job["remote_id"])
                status = result.get("status")
                if status == "publishing":
                    # The worker is saving the original output, possibly after
                    # an interrupted upload. Neither resubmit nor fetch early.
                    status = "running"
                if status not in TERMINAL | {"queued", "running"}:
                    raise ValueError("远端任务状态无效")
                if status in TERMINAL:
                    with self.db() as db:
                        job = self.load(db, identifier)
                        if job["status"] not in TERMINAL:
                            job["status"] = "timed_out" if cancel and expired and action != "cancel" and status == "cancelled" else status
                            self.save(db, job)
                if action == "result" and job["status"] == "completed" and "result" not in job:
                    response = await client.call_tool(execution["resultTool"], args, raise_on_error=False)
                    collected = _unwrap(response)
                    if job["tool"]["output"]["contract"] == "artifact-bundle-v1" and not find_output_bundle(collected):
                        raise ValueError("远端结果缺少声明的 Artifact bundle")
                    presentation = {}
                    await self.capture_app(client, presentation, execution["resultTool"], response)
                    with self.db() as db:
                        job = self.load(db, identifier)
                        job.setdefault("result", collected)
                        job.update(presentation)
                        self.save(db, job)
        if action == "cancel":
            if job["status"] not in TERMINAL:
                raise ValueError("尚未确认停止；不会为取消而重新提交")
            return {**self.receipt(job), "terminated": job["status"] == "cancelled", "reason": "already_finished"}
        if action == "result":
            if job["status"] not in TERMINAL or job["status"] == "completed" and "result" not in job:
                raise ValueError("任务结果尚未可用")
            result = job.get("result")
            # A declared JSON value is opaque business data. Even a key which
            # looks like a file reference must not become a download capability.
            plain = _literal(job["tool"]) and job["tool"]["output"]["contract"] == "json"
            bundle = None if plain else find_output_bundle(result)
            if bundle and job["target"].get("credential_binding") == job["target"]["server"]:
                bundle = {**bundle, "binding_fingerprint":job["target"]["credential_fingerprint"]}
            if job["status"] == "completed" and job["tool"]["output"]["contract"] == "artifact-bundle-v1" and not bundle:
                raise ValueError("远端结果缺少声明的 Artifact bundle")
            return {**self.receipt(job), "validated": job["status"] == "completed",
                    **({"result_type": "generic"} if job["tool"]["output"]["contract"] == "json" else {}),
                    "target_result": result if result is not None else {"error": job.get("error", "")},
                    **({"result_app": {**job["result_app"], "server": job["target"]["server"]}} if job.get("result_app") else {}),
                    "output_bundle": bundle}
        receipt = self.receipt(job)
        if orphaned and not job.get("remote_id"):
            receipt.update({"remote_outcome": "unknown"} if execution["mode"] == "blocking"
                           else {"submission_state": "unknown"})
        return receipt


async def submit_authorized(protocol, data):
    """submit_job after checking a worker credential or the station's private owner lease."""
    try:
        return await protocol.submit(data)
    except ValueError as exc:
        return {"submission_state": "not_sent", "error": str(exc)}


def create_app(protocol, token, registry_token, host, worker_token):
    from fastmcp import FastMCP
    from fastmcp.server.dependencies import get_http_headers
    from starlette.middleware import Middleware
    from starlette.middleware.base import BaseHTTPMiddleware

    server = FastMCP("BenchThread Job Protocol")
    from .job_skill_resources import JobSkillResources
    server.add_provider(JobSkillResources(protocol, host, _client))

    class Gate(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            registry = request.url.path.startswith("/api/v1/target-registrations")
            key = "x-target-registry-token" if registry else "authorization"
            expected = registry_token if registry else f"Bearer {token}"
            if (request.headers.get("host") != host or request.headers.get("origin")
                    or not hmac.compare_digest(request.headers.get(key, "").encode(), expected.encode())):
                return JSONResponse({"detail": "Job Protocol credential required"}, status_code=401)
            return await call_next(request)

    @server.custom_route("/api/v1/job-app", methods=["POST"])
    async def job_app(request):
        from .job_apps import access
        if not worker_token or not hmac.compare_digest(request.headers.get(WORKER_HEADER, "").encode(), worker_token.encode()):
            return JSONResponse({"detail": "结果界面不可用"}, status_code=403)
        try:
            return JSONResponse(await access(protocol, await request.json()))
        except Exception:
            return JSONResponse({"detail": "无法读取原任务的交互结果；计算不会重新提交"}, status_code=409)

    @server.custom_route("/api/v1/target-registrations", methods=["GET"])
    async def list_targets(request):
        return JSONResponse({"servers": [t["server"] for t in protocol.active()],
                             "configured_servers": sorted(protocol.configured_targets())})

    @server.custom_route("/api/v1/target-registrations/{name}/check", methods=["POST"])
    @server.custom_route("/api/v1/target-registrations/{name}", methods=["PUT", "GET", "DELETE"])
    async def registration(request):
        name = request.path_params["name"]
        try:
            if request.method in {"PUT", "POST"}:
                data = _wire(await request.json())
                if "credential_binding" in data:
                    data = protocol.personal_target(data, pin=True)
                info = await protocol.check_target(name, data)
                if request.method == "POST":
                    return JSONResponse(info)
                version = _digest(data)[:24]
                with protocol.db() as db:
                    db.execute("BEGIN IMMEDIATE")
                    rows = db.execute("SELECT data FROM targets WHERE id=?", (name,)).fetchall()
                    if any(json.loads(row[0])["owner"] != data["owner"] for row in rows):
                        raise ValueError("目标不属于当前所有者")
                    db.execute("UPDATE targets SET active=0 WHERE id=?", (name,))
                    data = {**data, "version": version}
                    db.execute("INSERT OR REPLACE INTO targets VALUES (?, ?, 1, ?)", (name, version, _json(data)))
                return JSONResponse(protocol.public(data))
            target = protocol.registration(name)
            if not target:
                return JSONResponse({"detail": "目标未启用"}, status_code=404)
            if request.method == "DELETE":
                with protocol.db() as db:
                    db.execute("UPDATE targets SET active=0 WHERE id=?", (name,))
                return JSONResponse({"status": "inactive"})
            return JSONResponse(protocol.public(target))
        except (ValueError, TypeError):
            return JSONResponse({"detail": "目标声明或远端工具契约无效"}, status_code=400)
        except Exception:
            return JSONResponse({"detail": "无法验证远端 MCP 连接"}, status_code=502)

    def require_worker():
        supplied = get_http_headers().get(WORKER_HEADER, "")
        if not worker_token or not hmac.compare_digest(supplied.encode(), worker_token.encode()):
            raise PermissionError("此操作只允许内置 Job Protocol 的后台队列")

    register_job_tools(server, protocol, require_worker)
    return server.http_app(path="/mcp", middleware=[Middleware(Gate)])


def register_job_tools(server, protocol, require_worker):
    """The same broker surface for HTTP workers and a private in-process worker."""
    @server.tool
    async def describe_target_tool(input: dict | None = None, input_config: dict | None = None, payload: dict | None = None) -> dict:
        """Read or validate the contract of an enabled asynchronous target."""
        return await protocol.describe(_input(input, input_config, payload))

    @server.tool
    async def submit_job(input: dict) -> dict:
        """Submit an authorized asynchronous task with a stable run ID."""
        require_worker()
        return await submit_authorized(protocol, input)

    @server.tool
    async def lookup_job_submission(input: dict) -> dict:
        """Read a previously recorded receipt without starting or scheduling a job."""
        require_worker()
        return protocol.lookup_submission(input)

    @server.tool
    async def get_job_status(input: dict) -> dict:
        """Check the original job without resubmitting it."""
        return await protocol.query(input, "status")

    @server.tool
    async def collect_job_result(input: dict) -> dict:
        """Collect the original job result and portable artifact references."""
        return await protocol.query(input, "result")

    @server.tool
    async def terminate_job(input: dict) -> dict:
        """Request cancellation of the original job and verify the outcome."""
        return await protocol.query(input, "cancel")

async def serve():
    from ..maintenance.runtime import running
    with running(os.environ.get("TCODE_WORKDIR"), worker=True):
        await _serve_owned()


async def _serve_owned():
    import threading
    import uvicorn

    protocol = JobProtocol(Path(os.environ["TCODE_JOB_PROTOCOL_STATE"]), json.loads(os.environ["TCODE_JOB_PROTOCOL_CONFIGS"]))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        app = create_app(protocol, os.environ[LOCAL_TOKEN], os.environ["TMCP_TARGET_REGISTRY_TOKEN"],
                         f"127.0.0.1:{port}", os.environ.pop(WORKER_TOKEN))
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", timeout_graceful_shutdown=2))
        threading.Thread(target=lambda: (sys.stdin.read(), setattr(server, "should_exit", True)), daemon=True).start()
        task = asyncio.create_task(server.serve(sockets=[sock]))
        while not server.started and not task.done():
            await asyncio.sleep(0.02)
        if server.started:
            ready = Path(os.environ["TCODE_JOB_PROTOCOL_READY"])
            temp = ready.with_suffix(".tmp")
            temp.write_text(str(port))
            temp.replace(ready)
        await task


if __name__ == "__main__":
    asyncio.run(serve())
