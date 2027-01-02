"""Local clients. A command on PATH is only a hint, never an account or permission.

Keep discovery read-only: no subprocesses, network, login files or shell startup scripts.
The command list is host-owned. Project configuration cannot supply executables or URLs.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys
from typing import NamedTuple

from . import client_routes


class Client(NamedTuple):
    name: str
    commands: tuple[str, ...]
    mode: str = "detected"
    note: str = ""


# Host-owned routes. Renderer requests carry a source id, never an address.
LOCAL_ENDPOINTS = {
    "local-ollama": ("http://127.0.0.1:11434", "/api/ps"),
    "local-lmstudio": ("http://127.0.0.1:1234", "/api/v1/models"),
    "local-llamacpp": ("http://127.0.0.1:8080", "/v1/models"),
}


# Command names and aliases checked against Orca's tui-agent-config and T3 Code's provider packages.
CLIENTS = {
    "opencode-go": Client("OpenCode Go", ("opencode", "opencode2"), "subscription"),
    "codex-chatgpt": Client("Codex", ("codex",), "subscription"),
    "local-ollama": Client("Ollama", ("ollama",), "local"),
    "local-lmstudio": Client("LM Studio", ("lms",), "local"),
    "local-llamacpp": Client("llama.cpp", ("llama-server",), "local"),
    "claude": Client("Claude Code", ("claude",)),
    "orca": Client("Orca CLI", ("orca", "orca-dev", "orca-ide")),
    "copilot": Client("GitHub Copilot CLI", ("copilot",)),
    "gemini": Client("Gemini CLI", ("gemini",)),
    "cursor": Client("Cursor CLI", ("cursor-agent",)),
    "kiro": Client("Kiro CLI", ("kiro-cli",)),
    "pi": Client("Pi", ("pi",)),
    "muse": Client("Muse Code", ("muse",)),
    "grok": Client("Grok", ("grok",)),
    "omp": Client("OMP", ("omp",)),
    "prime": Client("Prime Agent", ("prime-agent",)),
    "antigravity": Client("Antigravity", ("agy",)),
    "ante": Client("Ante", ("ante",)),
    "aider": Client("Aider", ("aider",)),
    "goose": Client("Goose", ("goose",)),
    "amp": Client("Amp", ("amp",)),
    "kilo": Client("Kilo Code", ("kilo",)),
    "crush": Client("Charm Crush", ("crush",)),
    "auggie": Client("Auggie", ("auggie",)),
    "autohand": Client("Autohand", ("autohand",)),
    "cline": Client("Cline", ("cline",)),
    "codebuddy": Client("CodeBuddy", ("codebuddy", "cbc")),
    "codebuff": Client("Codebuff", ("codebuff",)),
    "freebuff": Client("Freebuff", ("freebuff",)),
    "command-code": Client("Command Code", ("command-code",)),
    "deepseek": Client("DeepSeek Harness", ("dsh", "dsh-tui", "dst")),
    "reasonix": Client("Reasonix", ("reasonix",)),
    "zcode": Client("ZCode", ("zcode",)),
    "continue": Client("Continue", ("cn",)),
    "devin": Client("Devin", ("devin",)),
    "droid": Client("Droid", ("droid",)),
    "kimi": Client("Kimi Code", ("kimi", "kimi-code")),
    "vibe": Client("Mistral Vibe", ("vibe", "mistral-vibe")),
    "minimax": Client("MiniMax", ("minimax",)),
    "minimax-code": Client("MiniMax Code", ("mcode",)),
    "qoder": Client("Qoder CLI", ("qodercli", "qoder")),
    "qoder-cn": Client("Qoder CLI CN", ("qoderclicn", "qodercn")),
    "qwen": Client("Qwen Code", ("qwen",)),
    "rovo": Client("Atlassian CLI", ("acli",)),
    "hermes": Client("Hermes", ("hermes",)),
    "openclaw": Client("OpenClaw", ("openclaw",)),
    "trae": Client("TRAE CLI", ("traecli",)),
    "mimo": Client("MiMo Code", ("mimo",)),
    "openclaude": Client("OpenClaude", ("openclaude",)),
    "jcode": Client("JCode", ("jcode",)),
}
_COMMANDS = {name for spec in CLIENTS.values() for name in spec.commands} | {"node"}
CLIENT_KINDS = tuple(k for k, spec in CLIENTS.items() if spec.mode == "detected")
_COMMANDS.update(route.command for rs in client_routes.ROUTES.values() for route in rs)
_COMMANDS.update(client_routes.adapter_name(k) for k in CLIENT_KINDS)


def search_path():
    """GUI launches often lack user bin folders. Ignore relative PATH entries, also on Windows."""
    home = Path.home()
    folders = [os.getenv("TCODE_CLIENT_BIN_DIR"), *os.get_exec_path()]
    if os.name == "nt":
        if appdata := os.getenv("APPDATA"):
            folders.append(os.path.join(appdata, "npm"))
        folders.extend([home / "scoop/shims", home / ".lmstudio/bin"])
    else:
        folders.extend([home / sub for sub in (".local/bin", ".npm-global/bin", ".bun/bin",
                                                ".opencode/bin", ".lmstudio/bin", ".cargo/bin")])
        if sys.platform == "darwin":
            folders.extend(("/opt/homebrew/bin", "/usr/local/bin",
                            "/Applications/Ollama.app/Contents/Resources",
                            "/Applications/Codex.app/Contents/Resources"))
        folders.extend(("/usr/local/bin", "/usr/bin"))
    return tuple(dict.fromkeys(Path(p) for p in folders if p and os.path.isabs(p)))


def cli_path(name: str, folders=None) -> Path | None:
    if name not in _COMMANDS:
        return None
    extensions = (".exe", ".cmd", ".com") if os.name == "nt" else ("",)
    override = os.environ.get("TCODE_" + name.upper() + "_BIN") if name in ("codex", "opencode") else None
    if override:
        candidates = (Path(override),)
    else:
        candidates = (p / (name + ext) for p in (folders if folders is not None else search_path())
                      for ext in extensions)
    for path in candidates:
        if not path.is_absolute() or (os.name == "nt" and path.suffix.lower() not in extensions):
            continue
        try:
            if path.is_file() and os.access(path, os.X_OK):
                return path
        except OSError:
            continue
    return None


def discover(*, adapters=None) -> list[dict]:
    from .go_profile import login_database
    folders = search_path()
    adapters = adapters or {}
    result = []
    for kind, spec in CLIENTS.items():
        # An explicit host override pins the executable, including when the target is absent.
        commands = ("opencode",) if kind == "opencode-go" and os.getenv("TCODE_OPENCODE_BIN") else spec.commands
        command = next((c for c in commands if cli_path(c, folders)), "")
        found = bool(command)
        if kind == "opencode-go" and not found:
            db = login_database()
            found = db.is_absolute() and not db.is_symlink() and db.is_file()
        result.append({"id": kind, "name": spec.name, "mode": spec.mode, "detected": found,
                       "command": command or spec.commands[0], "commands": list(spec.commands), "note": spec.note,
                       "address": LOCAL_ENDPOINTS[kind][0].removeprefix("http://") if kind in LOCAL_ENDPOINTS else ""})
        if kind in CLIENT_KINDS:
            item = result[-1]
            item.update(client_routes.describe(kind, folders, found, adapters=adapters))
            if kind in client_routes.PICKABLE:
                item.update(adapter_selected=kind in adapters,
                            adapter_pick=kind not in adapters and not item.get("launch_id"))
    return result
