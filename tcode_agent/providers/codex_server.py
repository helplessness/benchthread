"""A short-lived official Codex App Server. No shell, API-key environment or raw login files."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import tempfile

from .subscriptions import SubscriptionBlocked
from .client_catalog import cli_path, search_path


class CodexBlocked(SubscriptionBlocked):
    pass


def command() -> list[str]:
    path = cli_path("codex")
    if not path:
        raise CodexBlocked("未检测到 Codex CLI。请安装官方 Codex CLI 并用 ChatGPT 登录。")
    args = [str(path)]
    if os.name == "nt" and path.suffix.lower() == ".cmd":
        # npm's Windows shim is not a trusted shell command. Run its fixed JS entry directly.
        entry = path.parent / "node_modules/@openai/codex/bin/codex.js"
        node = cli_path("node")
        if not node or not entry.is_file():
            raise CodexBlocked("请安装官方 Codex CLI 或指定可执行文件。")
        args = [str(node), str(entry)]
    # A forced-login policy may sign out a mismatched existing CLI login.
    # Check account/read before any model request instead of changing login policy.
    return [*args, "app-server", "--stdio",
            "-c", 'model_provider="openai"', "-c", 'chatgpt_base_url="https://chatgpt.com/backend-api"',
            "--disable", "hooks", "--disable", "apps", "--disable", "plugins",
            "--disable", "memories", "--disable", "shell_tool", "--disable", "multi_agent",
            "-c", "notify=[]", "-c", 'web_search="disabled"', "-c", "analytics.enabled=false"]


def environment() -> dict[str, str]:
    # The CLI owns its login. Keys, API URLs, proxies and host secrets are never forwarded.
    keep = ("PATH", "HOME", "USERPROFILE", "LANG", "LC_ALL", "TMPDIR", "TEMP", "TMP",
            "SystemRoot", "SYSTEMROOT", "WINDIR", "APPDATA", "LOCALAPPDATA", "CODEX_HOME",
            "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
    env = {k: os.environ[k] for k in keep if os.environ.get(k)}
    env["PATH"] = os.pathsep.join(map(str, search_path()))
    if home := env.get("CODEX_HOME"):
        if not Path(home).is_absolute():
            raise CodexBlocked("CODEX_HOME 必须是主机上的绝对路径。")
    return env


class Client:
    def __init__(self, process, cwd):
        self.process, self.cwd = process, cwd
        self.seq = 0
        self.queued = []

    async def send(self, obj):
        line = json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        self.process.stdin.write(line + b"\n")
        await self.process.stdin.drain()

    async def read(self):
        line = await self.process.stdout.readline()
        if not line:
            raise CodexBlocked("Codex CLI 已退出。请检查版本、ChatGPT 登录及 App Server 支持。")
        msg = json.loads(line)
        if not isinstance(msg, dict):
            raise CodexBlocked("Codex CLI 返回的消息无效。")
        return msg

    async def call(self, method, params):
        self.seq += 1
        await self.send({"method": method, "id": self.seq, "params": params})
        while True:
            msg = await self.read()
            if "method" in msg:
                event = msg["method"]
                if event in ("error", "model/rerouted") or ("id" in msg and event != "item/tool/call"):
                    raise CodexBlocked("Codex 请求失败或要求额外权限，已停止。")
                if event in ("item/tool/call", "item/agentMessage/delta", "item/completed",
                             "thread/tokenUsage/updated", "turn/completed", "account/updated"):
                    self.queued.append(msg)
                continue
            if msg.get("id") != self.seq or not isinstance(msg.get("result"), dict) or msg.get("error"):
                raise CodexBlocked(f"Codex CLI 未完成 {method}。请核对版本、登录和网络。")
            return msg["result"]

    async def event(self):
        return self.queued.pop(0) if self.queued else await self.read()

    async def close(self):
        if self.process.returncode is not None:
            return
        self.process.stdin.close()

        async def finish():
            # Drain the pipe without buffering it in memory. A cancelled process may be
            # blocked on stdout, e.g. a long message following a tool request.
            while await self.process.stdout.read(65_536):
                pass
            await self.process.wait()

        try:
            await asyncio.wait_for(finish(), 1)
        except asyncio.TimeoutError:
            if self.process.returncode is None:
                try:
                    self.process.kill()
                except ProcessLookupError:
                    pass
            try:
                await asyncio.wait_for(finish(), 2)
            except asyncio.TimeoutError:
                raise CodexBlocked("Codex 子进程未正常退出，已停止本轮。") from None


@asynccontextmanager
async def server():
    """Run outside the project. Never attach to, log out, or terminate the user's existing Codex."""
    try:
        with tempfile.TemporaryDirectory(prefix="benchthread-codex-") as folder:
            proc = await asyncio.create_subprocess_exec(
                *command(), cwd=folder, env=environment(), stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, limit=16 * 1024 * 1024,
            )
            client = Client(proc, folder)
            try:
                await client.call("initialize", {
                    "clientInfo": {"name": "benchthread", "title": "BenchThread", "version": "1.0.0"},
                    "capabilities": {"experimentalApi": True},
                })
                await client.send({"method": "initialized"})
                yield client
            finally:
                await asyncio.shield(client.close())
    except (OSError, TypeError, ValueError, KeyError, AttributeError, asyncio.IncompleteReadError):
        raise CodexBlocked("Codex 本机服务异常。未切换到 API，也不会自动重试。") from None
