"""Model steps over ACP. Never hand the workspace or its tool authority to the ACP agent.

Unlike the external harness driver, this endpoint offers no terminal, files, or
MCP servers. It accepts only a structured decision for the native agent loop.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
import json
import re

from .client_metering import BillingUnverified, PAUSE
from .client_process import Blocked, running, MAX_OUTPUT

MODEL = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:+/@-]{0,191}")
_UNSAFE_MODEL = re.compile(r"(?:^|[/_:.-])(auto|fallback|payg|metered|on-demand|fast)(?:$|[/_:.-])", re.I)


def allowed_model(name):
    return (isinstance(name, str) and MODEL.fullmatch(name) and ".." not in name
            and not _UNSAFE_MODEL.search(name))


def _options(rows):
    for opt in rows or []:
        if not isinstance(opt, dict):
            continue
        if isinstance(opt.get("options"), list):
            yield from (o for o in opt["options"] if isinstance(o, dict))
        else:
            yield opt


def _model_state(data):
    for opt in data.get("configOptions") or []:
        if not isinstance(opt, dict):
            raise Blocked("客户端的模型配置格式无效。")
        cid = opt.get("configId") or opt.get("id")
        if (opt.get("category") == "model" or cid == "model") and isinstance(cid, str):
            return cid, opt.get("currentValue"), list(_options(opt.get("options")))
    old = data.get("models") or {}
    if isinstance(old, dict):
        return "", old.get("currentModelId"), old.get("availableModels") or []
    return "", None, []


def _check_mode(data):
    # Only evaluate active selections, never the list of offered alternatives.
    def normalized(value):
        return re.sub("[^a-z0-9]", "", str(value).lower())

    modes = data.get("modes") or {}
    values = [data.get("currentModeId"), data.get("approvalMode"), data.get("permissionMode")]
    if isinstance(modes, dict):
        values.append(modes.get("currentModeId"))
    if data.get("autoApprove") is True or data.get("bypassPermissions") is True:
        values.append("autoApprove")
    for option in data.get("configOptions") or []:
        if not isinstance(option, dict):
            continue
        key = normalized(option.get("configId") or option.get("id"))
        current = option.get("currentValue")
        if key in {"mode", "sessionmode", "approvalmode", "permissionmode", "permissions"}:
            values.append(current)
        if normalized(current) not in {"false", "off", "disabled", "0", "never"}:
            if key in {"autoapprove", "yolo", "bypasspermissions", "fullauto"}:
                values.append(key)
            if key in {"fast", "fastmode", "usebalance", "overage", "extrausage", "ondemand",
                       "autofallback", "payg", "payasyougo", "paidfallback"}:
                raise BillingUnverified("客户端可能使用加速、自动回退或额外计费，请先在客户端关闭。")
    if any(normalized(value) in {"yolo", "bypasspermissions", "fullauto", "autoapprove",
                                 "dangerfullaccess", "dontask", "allowall"} for value in values):
        raise Blocked("客户端启用了自动批准或跳过权限确认，请先恢复普通模式。")


def _check_charge(row):
    # A CLI may report a charge in a usage_update before returning an empty
    # response. Such a signal must stop the turn before we accept a tool call.
    for usage in (row, row.get("usage") or {}):
        if not isinstance(usage, dict):
            raise Blocked("无法核对客户端用量。")
        if usage.get("charged") or usage.get("billedAmount"):
            raise BillingUnverified(PAUSE)
        cost = usage.get("cost")
        if isinstance(cost, dict):
            cost = cost.get("amount", True)
        if cost is not None and (type(cost) not in (int, float) or cost != 0):
            raise BillingUnverified(PAUSE)


def _check_status(data):
    # ACP authMethods advertises *possible* sign-in methods, not the selected one.
    for row in (data, data.get("account") or {}, data.get("_meta") or {}):
        if not isinstance(row, dict):
            continue
        _check_mode(row)
        if row.get("authenticated") is False or row.get("loggedIn") is False:
            raise Blocked("客户端没有登录。请在该客户端完成登录后再连接。")
        auth = " ".join(str(row.get(k) or "") for k in ("authMethod", "authType", "authMethodId", "billingSource"))
        unsafe = ("overageEnabled", "extraUsageEnabled", "isUsingOverage", "useBalance", "onDemandEnabled",
                  "autoFallback", "paidFallback", "fastModeEnabled")
        if (re.search(r"api[-_ ]?key|vertex|gateway|metered|pay[-_ ]?as|payg|credits|on[-_ ]?demand|balance|byok|overage", auth, re.I)
                or any(row.get(key) for key in unsafe)):
            raise BillingUnverified("客户端报告使用 API、额外点数或按量计费，已阻止调用。")
        _check_charge(row)
        if row.get("rateLimitReached") or row.get("quotaExceeded"):
            raise Blocked("客户端报告额度用尽，恢复前不再请求。")


def _model_name(option):
    return option.get("value") or option.get("modelId") or option.get("id")


def _catalog(options, extension, image, current):
    # Cursor's session-free catalog carries per-model defaults, including Fast.
    # An entry here cannot override a more restrictive session option.
    entries = {}
    excluded = set()
    for opt in [*options, *extension]:
        if not isinstance(opt, dict):
            raise Blocked("客户端模型目录格式无效。")
        name = _model_name(opt)
        if not allowed_model(name):
            continue
        try:
            _check_status(opt)
        except Blocked:
            excluded.add(name)
        if any(opt.get(k) for k in ("disabled", "requiresApiKey", "paidOnly", "requiresPayment",
                                    "onDemandOnly", "fastMode", "requiresCredits")):
            excluded.add(name)
        modalities = opt.get("inputModalities")
        supports = image and (not isinstance(modalities, list) or "image" in modalities)
        supports = supports and entries.get(name, {}).get("supports_images", True)
        entries[name] = dict(name=name, supports_images=supports, default=name == current)
    if options:
        # The extension may include models which this session cannot select.
        session_models = {_model_name(opt) for opt in options}
        entries = {k: v for k, v in entries.items() if k in session_models}
    if not options and not extension and allowed_model(current):
        entries[current] = dict(name=current, supports_images=image, default=True)
    return {k: v for k, v in entries.items() if k not in excluded}


class Connection:
    def __init__(self, proc, cwd):
        self.proc, self.cwd = proc, cwd
        self.seq = 0
        self.session = self.model = self.config_id = ""
        self.version = 1
        self.parts = []
        self.size = 0
        self.idle = None
        self.selecting = None

    async def send(self, **fields):
        blob = json.dumps({"jsonrpc": "2.0", **fields}, ensure_ascii=False,
                          allow_nan=False, separators=(",", ":")).encode("utf-8")
        if len(blob) > 24_000_000:
            raise Blocked("本轮内容超出客户端输入上限，请压缩上下文。")
        self.proc.stdin.write(blob + b"\n")
        await self.proc.stdin.drain()

    async def call(self, method, params, *, optional=False):
        from ..external_harness.transports.acp_stdio import read_acp_frame, AcpProtocolError
        self.seq += 1
        await self.send(id=self.seq, method=method, params=params)
        reply = None
        prompt = method == "session/prompt"
        while True:
            try:
                obj = await read_acp_frame(self.proc)
            except AcpProtocolError:
                raise Blocked("客户端断开或 ACP 响应格式异常，未自动重试。") from None
            if "method" in obj:
                if "id" in obj:
                    if obj["method"] == "session/request_permission":
                        await self.send(id=obj["id"], result={"outcome": {"outcome": "cancelled"}})
                    else:
                        await self.send(id=obj["id"], error={"code": -32601, "message": "Not enabled"})
                    raise Blocked("外部客户端尝试自行执行操作，已拒绝。请由工作台发起工具审批。")
                self.update(obj["method"], obj.get("params") or {}, prompt)
            elif type(obj.get("id")) is int and obj["id"] == self.seq and reply is None:
                if "error" in obj:
                    code = (obj.get("error") or {}).get("code")
                    if optional and code == -32601:
                        return {}
                    if code in (-32000, -32001, -32002):
                        raise Blocked("客户端未登录、订阅受限或需要确认。请先在官方客户端核对。")
                    raise Blocked(f"客户端未完成 {method}，请核对版本、模型和登录状态。")
                reply = obj.get("result")
                if not isinstance(reply, dict):
                    raise Blocked("ACP 回复缺少有效结果。")
                _check_status(reply)
            else:
                raise Blocked("客户端响应标识不匹配。")
            if reply is not None:
                if prompt and self.version == 2 and not reply.get("stopReason"):
                    if self.idle is None:
                        continue
                    return self.idle
                return reply

    def update(self, method, params, prompt):
        if method in ("account/updated", "account/changed", "session/closed", "model/rerouted", "error"):
            raise Blocked("客户端会话、账号或模型已变更，请重新确认。")
        if method != "session/update":
            if method in ("usage/update", "usage/updated", "billing/updated"):
                _check_status(params)
            return
        if self.session and params.get("sessionId") != self.session:
            raise Blocked("收到其他会话的消息，已停止。")
        _check_status(params)
        update = params.get("update") or {}
        event = update.get("sessionUpdate", "")
        _check_status(update)
        if event.startswith("tool_call") or event in ("approval_request", "permission_request"):
            raise Blocked("客户端启动了独立工具，已中止。本模式只允许工作台审批和执行工具。")
        if event in ("config_option_update", "current_model_update", "model_update"):
            current = _model_state(update)[1] or update.get("modelId") or update.get("currentModelId")
            expected = self.model if prompt else self.selecting
            if expected and current and current != expected:
                raise Blocked("客户端切换了模型，已中止。")
        if not prompt:
            return
        if event == "state_update" and update.get("state") == "idle":
            self.idle = {"stopReason": "end_turn", **update}
        if event in ("agent_message_chunk", "agent_message"):
            content = update["content"]
            for part in content if isinstance(content, list) else [content]:
                if part.get("type") != "text" or not isinstance(part.get("text"), str):
                    raise Blocked("本轮只接受客户端提供的文本决策。")
                text = part["text"]
                self.size += len(text.encode())
                if self.size > MAX_OUTPUT:
                    raise Blocked("客户端响应过大。")
                self.parts.append(text)

    async def start(self, kind):
        client = {"name": "benchthread", "version": "1.0.0"}
        # Both field sets negotiate with v1 and v2 peers in a single handshake.
        init = await self.call("initialize", {"protocolVersion": 2, "info": client, "capabilities": {},
            "clientInfo": client, "clientCapabilities": {
                "terminal": False, "fs": {"readTextFile": False, "writeTextFile": False}}})
        if type(init.get("protocolVersion")) is not int or init["protocolVersion"] not in (1, 2):
            raise Blocked("此客户端的 ACP 版本暂不支持。")
        # Some v1 implementations report version 2 with v1 fields.
        self.version = 2 if init["protocolVersion"] == 2 and "info" in init else 1
        methods = init.get("authMethods") or []
        if methods and all(re.search(r"api[-_ ]?key|vertex|gateway", str(m.get("id")), re.I) for m in methods):
            raise Blocked("客户端只声明了按量服务的登录方式。")
        capabilities = init.get("agentCapabilities") or init.get("capabilities") or {}
        inputs = capabilities.get("promptCapabilities") or (capabilities.get("session") or {}).get("prompt") or {}
        image = inputs.get("image") is True or isinstance(inputs.get("image"), dict)
        extension = []
        if kind == "cursor":
            extra = await self.call("cursor/list_available_models", {}, optional=True)
            extension = extra.get("models") or []
        session = await self.call("session/new", {"cwd": self.cwd, "mcpServers": []})
        self.session = session.get("sessionId")
        if not isinstance(self.session, str) or not self.session or len(self.session) > 1024:
            raise Blocked("客户端没有建立独立会话。")
        self.config_id, self.model, options = _model_state(session)
        if not isinstance(options, list) or not isinstance(extension, list) or max(len(extension), len(options)) > 500:
            raise Blocked("无法核对客户端模型目录。")
        models = _catalog(options, extension, image, self.model)
        if not models:
            raise Blocked("没有可锁定的套餐模型。请检查登录、自动路由、Fast 加速和额外消费设置。")
        agent = init.get("agentInfo") or init.get("info") or {}
        return models, (agent.get("name"), agent.get("version"), self.version), session

    async def select(self, model):
        if model != self.model:
            self.selecting = model
            if self.config_id:
                params = {"sessionId": self.session, "configId": self.config_id, "value": model}
                if self.version == 2:
                    params["type"] = "id"
                result = await self.call("session/set_config_option", params)
                if _model_state(result)[1] != model:
                    raise Blocked("客户端没有确认选中的模型。")
            else:
                if self.version == 2:
                    raise Blocked("该客户端未提供可切换的模型选项。")
                result = await self.call("session/set_model", {"sessionId": self.session, "modelId": model})
            observed = _model_state(result)[1]
            if any(reported != model for reported in (observed, result.get("modelId"), result.get("currentModelId"))
                   if reported is not None):
                raise Blocked("客户端返回的模型与选择不一致。")
            self.selecting = None
        self.model = model

    async def prompt(self, content):
        try:
            result = await self.call("session/prompt", {"sessionId": self.session, "prompt": content})
            if (result.get("error") or result.get("stopReason") != "end_turn"
                    or result.get("modelId", self.model) != self.model):
                raise Blocked("客户端没有正常完成当前模型步骤，未自动重发。")
            return "".join(self.parts), result.get("usage"), result.get("modelId")
        except BaseException:
            with suppress(Exception):
                async with asyncio.timeout(0.3):
                    await self.send(method="session/cancel", params={"sessionId": self.session})
            raise


@asynccontextmanager
async def connect(launch):
    async with running(launch, launch.route.args) as (proc, cwd):
        yield Connection(proc, cwd)
