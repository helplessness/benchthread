"""A deliberately small offline process. No framework imports or network calls."""

import json
import os
import sys
import time
from pathlib import Path

exe = Path(__file__)
root = exe.parent
mode = (root / "mode").read_text().strip() if (root / "mode").exists() else "ok"
cmd = exe.name.removesuffix(".exe")
argv = sys.argv[1:]
assert Path.cwd() != root and Path.cwd().name.startswith("bt-client-")
assert not [
    k
    for k in os.environ
    if k.endswith(("_API_KEY", "_TOKEN", "_ENDPOINT"))
    or k in ("HTTP_PROXY", "HTTPS_PROXY", "TCODE_CONFIG_ROOT", "PYTHONPATH")
]


def log(**fields):
    with (root / "events").open("a") as file:
        os.write(
            file.fileno(),
            (json.dumps({"cmd": cmd, "mode": mode, **fields}, separators=(",", ":")) + "\n").encode(),
        )


def send(item):
    print(json.dumps(item, separators=(",", ":")), flush=True)


def rpc(obj):
    send(dict(jsonrpc="2.0", **obj))


if cmd in {"claude", "cursor-agent", "gemini"}:
    assert "TCODE_CLIENT_LOGIN_HOME" not in os.environ
log(event="start", argv=argv, profile=Path(os.environ["USERPROFILE"]).name)
email = ("other" if mode == "changed" else "person") + "@laboratory.invalid"
if cmd == "claude" and argv[-2:] == ["auth", "status"]:
    assert "--safe-mode" in argv and "--restricted" in argv
    send(
        dict(
            loggedIn=mode != "empty",
            subscriptionType="max",
            apiProvider="firstParty",
            authMethod="apiKey" if mode == "api" else "claude.ai",
            email=email,
            orgId="workspace",
            extraUsageEnabled=mode == "overage",
        )
    )
    sys.exit(0)
if cmd == "cursor-agent" and argv[-1] == "status":
    print(
        "Not logged in"
        if mode == "empty"
        else "Logged in as " + email + (" (API key)" if mode == "api" else "")
    )
    sys.exit(0)


def decision(content, model):
    prompt = content[0]["text"]
    req = json.loads(prompt[prompt.index('{"messages":') :])
    tools = {t["name"]: t["parameters"] for t in req["tools"]}
    messages = req["messages"]
    got = [m["content"] for m in messages if m["role"] == "tool"]
    assert all(p["type"] == "image" for p in content[1:])
    log(event="model", model=model, tools=list(tools), results=len(got), images=len(content) - 1)
    if mode == "hang":
        time.sleep(70)
    if mode == "invalid":
        return '{"calls":[],"answer":"ambiguous"}'
    if mode == "duplicate":
        return '{"answer":"first","answer":"second"}'
    if mode == "unknown":
        return '{"calls":[{"name":"download","arguments":{}}]}'
    if mode == "badargs":
        return '{"calls":[{"name":"host_read","arguments":{"key":1}}]}'
    if mode == "double":
        return '{"calls":[{"name":"host_read","arguments":{"key":"value"}},{"name":"host_read","arguments":{"key":"value"}}]}'
    if "host_read" in tools:
        if not got:
            assert '"commentary"' in prompt
            return json.dumps({
                "calls": [{"name": "host_read", "arguments": {"key": "value"}}],
                "commentary": {"summary": "I’ll check the original.", "strategic_intent": "That will settle the discrepancy."},
            })
        assert (
            got[-1] == "synthetic approval"
            and messages[-1]["tool_call_id"] == messages[-2]["tool_calls"][0]["id"]
        )
        return '{"answer":"host approved"}'
    raise AssertionError("Unexpected host tool list")


if cmd == "claude":
    assert "--safe-mode" in argv and "--restricted" in argv
    assert (
        "-p" in argv
        and argv[argv.index("--tools") + 1] == ""
        and "--strict-mcp-config" in argv
        and "--no-session-persistence" in argv
    )
    model = argv[argv.index("--model") + 1]
    content = json.loads(input())["message"]["content"]
    answer = decision(content, model)
    used = "claude-" + ("haiku" if mode == "reroute" else model) + "-4-6"
    if mode in ("claude_limit", "claude_overage", "claude_exhausted"):
        send(
            {
                "type": "rate_limit_event",
                "rate_limit_info": dict(
                    status="rejected" if mode == "claude_exhausted" else "allowed",
                    rateLimitType="five_hour",
                    utilization=0.34,
                    resetsAt=int(time.time()) + 3200,
                    overageStatus=("allowed" if mode == "claude_overage" else "rejected"),
                ),
            }
        )
    send({"type": "assistant", "message": {"model": used, "content": [{"type": "text", "text": answer}]}})
    send(
        {
            "type": "result",
            "is_error": False,
            "subtype": "success",
            "modelUsage": {used: {}},
            "usage": {"input_tokens": 7, "output_tokens": 2},
            "num_turns": 1,
            "result": answer,
            "permission_denials": [] if mode != "permission" else [1],
        }
    )
    sys.exit(0)
session = "temporary"
config = mode in ("config", "v2") or cmd == "gemini"
model = "alpha"


def options():
    return {
        "configOptions": [
            {
                "type": "select",
                "id": "model",
                "category": "model",
                "currentValue": model,
                "options": [
                    {
                        "group": "selected",
                        "options": [
                            {"value": "alpha"},
                            {"value": "beta"},
                            {"value": "auto"},
                            {"value": "fast"},
                        ],
                    }
                ],
            }
        ]
    }


def event(kind, **fields):
    rpc(
        dict(
            method="session/update",
            params={
                "sessionId": session if mode != "wrong" else "other",
                "update": {"sessionUpdate": kind, **fields},
            },
        )
    )


for line in sys.stdin:
    row = json.loads(line)
    method = row.get("method")
    log(event=method or "response")
    args = row.get("params", {})
    if method == "initialize":
        assert not args["clientCapabilities"]["terminal"] and not any(
            args["clientCapabilities"]["fs"].values()
        )
        result = (
            {
                "protocolVersion": 2,
                "info": {"name": "synthetic"},
                "capabilities": {"session": {"prompt": {"image": {}}}},
            }
            if mode == "v2"
            else {
                "protocolVersion": 1,
                "agentInfo": {"name": "synthetic"},
                "agentCapabilities": {"promptCapabilities": {"image": True}},
            }
        )
        if mode == "api":
            result["authMethods"] = [{"id": "gemini-api-key"}]
    elif method == "session/new":
        assert Path(args["cwd"]).resolve() == Path.cwd() and args["mcpServers"] == []
        result = {
            "sessionId": session,
            "account": {
                "id": email,
                "email": email,
                "loggedIn": mode != "empty",
                "plan": "synthetic",
                "overageEnabled": mode == "overage",
            },
        }
        if mode == "quota":
            result["quotaExceeded"] = True
        if mode == "balance":
            result["_meta"] = {"billingSource": "balance"}
        if mode == "autoapprove":
            result["autoApprove"] = True
        if mode == "noidentity":
            result.pop("account")
        if config:
            result.update(options())
        elif mode != "extension":
            result["models"] = {
                "currentModelId": model,
                "availableModels": [{"modelId": m} for m in ("alpha", "beta", "fast", "auto", "payg")]
                + [{"modelId": "paid", "paidOnly": True}],
            }
    elif method == "cursor/list_available_models":
        assert args == {}
        if mode == "legacy":
            rpc({"id": row["id"], "error": {"code": -32601, "message": "unsupported"}})
            continue
        fast = {"id": "fast", "type": "select", "currentValue": "true" if mode == "cursor_fast" else "false"}
        result = {"models": [{"value": "alpha", "name": "First", "configOptions": [fast]},
                             {"value": "beta", "name": "Second"},
                             {"value": "more", "name": "Not in this session", "requiresCredits": True}]}
    elif method == "session/set_config_option":
        assert args["configId"] == "model"
        if mode == "v2":
            assert args["type"] == "id"
        model = args["value"]
        result = options()
    elif method == "session/set_model":
        model = args["modelId"]
        if mode == "select_redirect":
            event("current_model_update", modelId="wrong")
        result = {}
        if mode == "select_fast":
            result["configOptions"] = [{"id": "fast", "type": "select", "currentValue": "true"}]
    elif method == "session/prompt":
        assert args["sessionId"] == session
        answer = decision(args["prompt"], model)
        if mode == "permission":
            rpc(dict(id="request", method="session/request_permission", params={"sessionId": session}))
            continue
        if mode == "stream_cost":
            event("usage_update", used=155, size=200000, cost={"amount": 0.25, "currency": "USD"})
        if mode == "selftool":
            event("tool_call", toolCallId="forbidden")
        if mode == "reroute":
            event("current_model_update", modelId="other")
        if mode == "v2":
            rpc({"id": row["id"], "result": {}})
        for text in (answer[:4], answer[4:]):
            event("agent_message_chunk", content={"type": "text", "text": text})
        result = {
            "stopReason": "end_turn",
            "usage": {"inputTokens": 7, "outputTokens": 2},
            "modelId": model,
        }
        if mode == "cost":
            result["usage"]["cost"] = {"amount": 1, "currency": "USD"}
        if mode == "v2":
            event("state_update", state="idle", **result)
            continue
    elif method == "session/cancel":
        break
    else:
        break
    rpc({"id": row["id"], "result": result})
