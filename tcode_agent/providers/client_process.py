"""Process boundary for one approved, host-pinned client. Never run inside the project."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
import json
import os
from pathlib import Path
import sys
import tempfile

from . import subscriptions as sub
from .client_catalog import CLIENTS, cli_path, search_path
from .client_routes import Route, executable_stamp, resolve

Blocked = sub.SubscriptionBlocked
MAX_OUTPUT = 2_000_000


def _folder(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise Blocked("客户端独立目录无效。")
    if hasattr(os, "getuid") and (path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077):
        raise Blocked("客户端目录必须仅当前用户可访问。")
    return path


def profile_path(kind):
    root = sub.directory()
    if kind not in sub.CLIENTS or root is None:
        raise Blocked("客户端不在主机目录中。")
    return root / "clients" / kind


def _program(path):
    if os.name != "nt" or path.suffix.lower() != ".cmd":
        return (str(path),)
    # npm shims are shell scripts. Resolve known entry points without cmd.exe.
    npm = {
        "claude": "@anthropic-ai/claude-code", "gemini": "@google/gemini-cli",
        "copilot": "@github/copilot", "qwen": "@qwen-code/qwen-code",
        "cline": "cline", "auggie": "@augmentcode/auggie", "kilo": "@kilocode/cli",
        "grok": "@xai-official/grok", "pi-acp": "pi-acp",
        "codebuddy": "@tencent-ai/codebuddy-code", "mcode": "@minimax-ai/code-acp",
    }
    node = cli_path("node")
    package = npm.get(path.stem)
    if package and node and node.suffix.lower() == ".exe":
        root = (path.parent / "node_modules" / package).resolve(strict=True)
        entry = json.loads((root / "package.json").read_text(encoding="utf8")).get("bin")
        target = entry.get(path.stem) if isinstance(entry, dict) else entry
        if isinstance(target, str):
            script = (root / target).resolve(strict=True)
            if script.is_relative_to(root) and script.is_file() and script.suffix.lower() in (".js", ".cjs", ".mjs"):
                return str(node), str(script)
    raise Blocked("当前 Windows 启动脚本无法安全解析。请使用独立可执行文件。")


@dataclass(frozen=True)
class Launch:
    kind: str
    route: Route
    path: Path
    stamp: str
    profile: Path
    login_home: Path

    @property
    def official(self):
        return self.route.mode != "adapter" and self.kind in ("claude", "cursor", "gemini")

    def check(self):
        entry = resolve(self.kind)
        if (entry != (self.route, self.path) or
                executable_stamp(self.route, self.path) != self.stamp):
            raise Blocked("客户端程序已变化，请重新检测和授权。")

    def environment(self, folder):
        # Allowlist rather than removing a few known keys. A terminal may have
        # cloud credentials, API endpoints, proxies or language startup hooks.
        env = {k: os.environ[k] for k in ("LANG", "LC_ALL", "SystemRoot", "SYSTEMROOT", "WINDIR")
               if os.environ.get(k)}
        home = self.profile
        env.update(HOME=str(home), USERPROFILE=str(home), TMPDIR=folder, TEMP=folder, TMP=folder,
                   XDG_CONFIG_HOME=str(home / ".config"), XDG_DATA_HOME=str(home / ".local/share"),
                   XDG_CACHE_HOME=str(home / ".cache"), PATH=os.pathsep.join(map(str, search_path())),
                   NO_COLOR="1", NO_PROXY="*", no_proxy="*", PYTHONNOUSERSITE="1",
                   DISABLE_TELEMETRY="1", DISABLE_AUTOUPDATER="1", DO_NOT_TRACK="1")
        if os.name == "nt":
            env.update(APPDATA=str(home / "AppData/Roaming"), LOCALAPPDATA=str(home / "AppData/Local"))
        if self.official and self.kind == "claude":
            env.update(CLAUDE_CONFIG_DIR=str(self.login_home / ".claude"),
                       CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1", CLAUDE_CODE_TMPDIR=folder,
                       CLAUDE_CODE_SAFE_MODE="1",
                       CLAUDE_CODE_DISABLE_BACKGROUND_TASKS="1")
        if self.official and self.kind == "gemini":
            env["GEMINI_CLI_HOME"] = str(self.login_home)
        if self.official and self.kind == "cursor":
            # The Cursor CLI owns its login. Never read its credential files.
            # Use a private config folder for tools, permissions and history.
            env["CURSOR_CONFIG_DIR"] = str(home / ".cursor")
            if sys.platform == "darwin":
                env["HOME"] = str(self.login_home)
        return env


def prepare(kind, stamp):
    if not sub.desktop() or kind not in sub.CLIENTS:
        raise Blocked("请由本机桌面授权客户端。")
    entry = resolve(kind)
    if not entry:
        raise Blocked(f"找不到 {CLIENTS[kind].name} 的接入程序，请检查安装或适配器。")
    route, path = entry
    if not stamp or executable_stamp(route, path) != stamp:
        raise Blocked("客户端或路径已更改，请重新检测并核对本机程序。")
    folder = profile_path(kind)
    _folder(folder.parent)
    _folder(folder)
    home = Path(os.environ.get("TCODE_CLIENT_LOGIN_HOME") or Path.home())
    if not home.is_absolute():
        raise Blocked("本机登录目录必须由桌面指定。")
    return Launch(kind, route, path, stamp, folder, home)


@asynccontextmanager
async def running(launch, args):
    from ..external_harness.process_manager import HarnessProcessManager

    launch.check()
    with tempfile.TemporaryDirectory(prefix="bt-client-") as cwd:
        proc = await asyncio.create_subprocess_exec(
            *_program(launch.path), *args, env=launch.environment(cwd), cwd=cwd,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=MAX_OUTPUT + 1,
            start_new_session=os.name == "posix",
        )
        try:
            yield proc, cwd
        finally:
            if proc.stdin:
                proc.stdin.close()

            async def finish():
                if proc.returncode is None:
                    await HarnessProcessManager().terminate(proc)
                with suppress(TimeoutError):
                    async with asyncio.timeout(1):
                        while await proc.stdout.read(65536):
                            pass
                        await proc.wait()
                if proc.returncode is None:
                    raise Blocked("客户端未正常停止，请检查后再发起请求。")
            await asyncio.shield(finish())


async def capture(launch, args, data=None, *, limit=MAX_OUTPUT):
    async with running(launch, args) as (proc, _):
        if data is not None:
            proc.stdin.write(data)
            await proc.stdin.drain()
        proc.stdin.close()
        data = bytearray()
        while chunk := await proc.stdout.read(65536):
            data.extend(chunk)
            if len(data) > limit:
                raise Blocked("客户端输出过大，已停止。")
        if await proc.wait() != 0:
            if args and args[-1] == "status":
                raise Blocked(f"未能确认 {CLIENTS[launch.kind].name} 登录，请先在官方客户端登录或更新版本。")
            raise Blocked(f"{CLIENTS[launch.kind].name} 没有完成请求。请核对客户端版本、登录及用量。")
        return data.decode("utf-8").strip()
