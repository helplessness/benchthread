"""Local executable contracts, independent of account grants and runtime capabilities.

A launch recipe is NOT a claim that the installed version can sign in, select
a model, use tools, or enforce a budget. See desktop/CLIENTS.md for provenance.
Do not use a shell, start a package manager, or guess flags from a TUI name.
"""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path


@dataclass(frozen=True)
class Route:
    command: str
    args: tuple[str, ...] = ()
    mode: str = "acp"


# Prefer the CLI's own protocol when available. Only choose among aliases
# BEFORE the user reviews an executable. There is no failover after review.
ROUTES: dict[str, tuple[Route, ...]] = {
    "claude": (Route("claude", ("--safe-mode", "--restricted", "auth", "status"), "claude"),),
    "cursor": (Route("cursor-agent", ("--disable-auto-update", "acp")),),
    "gemini": (Route("gemini", ("--acp", "--approval-mode", "default")),),
    "antigravity": (Route("agy", ("acp", "--process-per-session")),
                    Route("antigravity", ("acp", "--process-per-session"))),
    "copilot": (Route("copilot", ("--acp",)),),
    "kiro": (Route("kiro-cli", ("acp",)),),
    "muse": (Route("muse", ("acp",)),),
    "grok": (Route("grok", ("agent", "stdio")),),
    "omp": (Route("omp", ("acp",)),),
    "prime": (Route("prime-agent", ("--mode", "acp")),),
    "ante": (Route("ante", ("acp",)),),
    "goose": (Route("goose", ("acp",)),),
    "kilo": (Route("kilo", ("acp",)),),
    "crush": (Route("crush", ("acp",)),),
    "auggie": (Route("auggie", ("--acp",)),),
    "autohand": (Route("autohand", ("--acp",)),),
    "cline": (Route("cline", ("--acp",)),),
    "codebuddy": (Route("codebuddy", ("--acp",)), Route("cbc", ("--acp",))),
    "command-code": (Route("command-code", ("acp",)),),
    "deepseek": (Route("dsh", ("--profile", "acp")),),
    "reasonix": (Route("reasonix", ("acp",)),),
    "devin": (Route("devin", ("acp",)),),
    "droid": (Route("droid", ("exec", "--output-format", "acp-daemon")),),
    "kimi": (Route("kimi", ("acp",)), Route("kimi-code", ("acp",))),
    "minimax-code": (Route("mcode", ("acp",)),),
    "qoder": (Route("qodercli", ("--acp",)), Route("qoder", ("--acp",))),
    "qoder-cn": (Route("qoderclicn", ("--acp",)), Route("qodercn", ("--acp",))),
    "qwen": (Route("qwen", ("--acp",)),),
    "rovo": (Route("rovo", ("acp",)), Route("acli", ("rovodev", "acp"))),
    "hermes": (Route("hermes", ("acp",)),),
    "openclaw": (Route("openclaw", ("acp",)),),
    "trae": (Route("traecli", ("acp", "serve")),),
    "mimo": (Route("mimo", ("acp",)),),
    "jcode": (Route("jcode", ("acp",)),),
    # These entry points belong to a separate installed ACP adapter.
    "amp": (Route("amp-acp"),),
    "pi": (Route("pi-acp"),),
    "vibe": (Route("vibe-acp"),),
    "zcode": (Route("zcode-acp"),),
}

NOTES = {
    "claude": "官方 Claude Code · 个人 Pro、Max 或 Ultra 登录，需关闭额外用量",
    "cursor": "通过 Cursor CLI 查询登录和 ACP 模型，需关闭按量使用",
    "gemini": "Gemini CLI 个人版已停服。仅适用于仍有效的组织订阅，也可另选 Antigravity",
    "antigravity": "Google 的独立客户端。请自行核实账号和套餐，不会沿用 Gemini 授权",
    "ante": "使用 ante acp，另需安装 ante-acp",
    "openclaw": "使用已配置的网关。请先确认目标、工具权限和费用",
    "rovo": "需要 Rovo Dev 的 ACP 组件。检测到 acli 不代表已安装该组件",
    "droid": "需要支持 acp-daemon 的 Droid 版本",
}

BRIDGES = {"amp", "pi", "vibe", "zcode"}
# Only clients without a direct, built-in command can use the file picker.
PICKABLE = BRIDGES | {"orca", "aider", "codebuff", "freebuff", "continue", "minimax", "openclaude"}
PREFIX = "client-"


def adapter_name(kind):
    return f"benchthread-{kind}-acp"


def private_bin() -> Path:
    folder = os.getenv("TCODE_CLIENT_BIN_DIR")
    login_home = Path(os.getenv("TCODE_CLIENT_LOGIN_HOME") or Path.home())
    home = login_home if login_home.is_absolute() else Path.home()
    return Path(folder) if folder and Path(folder).is_absolute() else home / ".local/share/benchthread/adapters"


def adapter_file(kind, filename, workdir):
    """Register one native-picker selection. No shell, flags, downloads or grants."""
    from .subscriptions import SubscriptionBlocked
    if (kind not in PICKABLE or not isinstance(filename, str) or not filename.isprintable()
            or not filename.strip() or filename.startswith(("//", "\\\\")) or not Path(filename).is_absolute()):
        raise SubscriptionBlocked("请选择本机已有的独立 ACP 可执行文件。")
    path = Path(filename)
    target = path.resolve(strict=True)
    if (not target.is_file() or not os.access(target, os.X_OK)
            or (os.name == "nt" and (target.suffix.lower() != ".exe" or path.suffix.lower() != ".exe"))
            or target.is_relative_to(Path(workdir).resolve())
            or path.is_relative_to(Path(workdir).resolve())):
        raise SubscriptionBlocked("请选择已安装在工作区之外的 ACP 可执行文件。Windows 仅支持 .exe。")
    stat = target.stat()
    if hasattr(os, "getuid") and (stat.st_uid not in (0, os.getuid()) or stat.st_mode & 0o022):
        raise SubscriptionBlocked("请使用属于本人或系统的程序，且不允许其他用户写入。")
    route = Route(adapter_name(kind), mode="adapter")
    return {"path": str(path), "stamp": executable_stamp(route, path)}


def resolve(kind, folders=None, *, adapters=None):
    """An explicit host adapter overrides the built-in recipe, never a workspace command."""
    from .client_catalog import cli_path
    custom = adapter_name(kind)
    if kind in PICKABLE:
        if adapters is None:
            from . import subscriptions as sub
            adapters = sub.read_state().get("adapters", {}) if sub.desktop() else {}
        if kind in adapters:
            # A moved, removed or changed file must never fall through to PATH.
            try:
                saved = adapters[kind]
                route = Route(custom, mode="adapter")
                path = Path(saved["path"])
                if (path.is_absolute() and path.is_file() and os.access(path, os.X_OK)
                        and (os.name != "nt" or path.suffix.lower() == ".exe")
                        and executable_stamp(route, path) == saved["stamp"]):
                    return route, path
            except (OSError, KeyError, TypeError, ValueError, RuntimeError):
                pass
            return None
    if path := cli_path(custom, (private_bin(),)):
        return Route(custom, mode="adapter"), path
    for route in ROUTES.get(kind, ()):
        if path := cli_path(route.command, folders):
            return route, path
    return None


def executable_stamp(route, path):
    info = path.stat()
    data = [route.command, route.args, route.mode, str(path), str(path.resolve(strict=True)),
            info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
    return sha256(json.dumps(data).encode()).hexdigest()


def describe(kind, folders, present, *, adapters):
    entry = resolve(kind, folders, adapters=adapters)
    if kind in adapters and not entry:
        return dict(mode="detected", detected=True, note="适配器已移动、更新或不可用，请移除后重新选择。")
    if entry:
        route, path = entry
        try:
            stamp = executable_stamp(route, path)
        except OSError:
            return dict(mode="detected", note="客户端已发生变化，请重新检测。")
        transport = "Claude Code CLI" if route.mode == "claude" else "ACP"
        note = NOTES.get(kind, "通过本地 ACP 协议核对客户端与模型")
        if route.mode == "adapter":
            note = "通过你指定的本地 ACP 适配器连接，需核对程序和计费方式"
        return dict(mode="client", detected=True, command=route.command, launch_id=stamp,
                    transport=transport, executable=str(path), argv=list(route.args), note=note)
    expected = ROUTES.get(kind, ())
    if not expected or kind in BRIDGES or present:
        command = expected[0].command if expected else adapter_name(kind)
        note = f"需要本地适配器 {command}" if not expected or kind in BRIDGES else f"需要命令 {command}"
        location = str(private_bin() / (command + (".exe" if os.name == "nt" else ""))) if not expected else ""
        return dict(mode="detected", note=note, requires=command, adapter_path=location)
    return dict(mode="client", transport="Claude Code CLI" if kind == "claude" else "ACP",
                note=NOTES.get(kind, "支持本机 ACP 连接，需核对所装版本"))
