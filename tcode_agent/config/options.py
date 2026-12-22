"""Config option helpers and reserved template values."""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
from pathlib import Path
import threading
from typing import Any


_ENV_VALUE_RE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")

# Exact references shipped in the public templates, not provider or model-name patterns.
TEMPLATE_MODEL_REFS = frozenset({"demo/your-model-id", "demo/your-vision-model-id"})
TEMPLATE_MODEL_SETUP_HINT = "这是示例模型，请在设置中添加模型，或在 tcode.json 中填写实际模型 ID。"

# Values from Electron's private startup pipe must never enter os.environ.
_desktop_keys: dict[str, str] = {}
_desktop_name = re.compile(r"TCODE_DESKTOP_MODEL_[A-Z0-9_]{1,64}_KEY")


def set_desktop_keys(values: dict[str, str], *, reset: bool = False) -> None:
    if not isinstance(values, dict) or any(
        not _desktop_name.fullmatch(name) or not isinstance(key, str) or len(key) > 8192
        for name, key in values.items()
    ):
        raise ValueError("invalid desktop model credential")
    if reset:
        _desktop_keys.clear()
    if _channel is None:
        _desktop_keys.update(values)


class DesktopKeyChannel:
    """One bounded request at a time, on the private, non-inheritable Electron pipe."""

    def __init__(self, fd: int):
        self.owner = os.getpid()
        self.service_values: dict[str, str] | None = None
        self.lock = threading.Lock()
        self.pipe = socket.socket(fileno=fd)
        self.pipe.set_inheritable(False)
        self.pipe.settimeout(5)

    def lookup(self, name: str, service: dict, *, check: bool):
        if os.getpid() != self.owner or not _desktop_name.fullmatch(name):
            raise PermissionError("Not a desktop key recipient")
        service_id = [service["kind"], service["protocol"], service["base_url"].strip().rstrip("/")]
        encoded = json.dumps(service_id, separators=(",", ":"), ensure_ascii=False)
        endpoint = hashlib.sha256(encoded.encode()).hexdigest()
        action = "has" if check else "read"
        return self.exchange(f"{action} {name} {endpoint}", check=check)

    def exchange(self, request: str, *, check: bool = False):
        if os.getpid() != self.owner:
            raise PermissionError("Not a desktop key recipient")
        with self.lock:
            try:
                self.pipe.sendall((request + "\n").encode("ascii"))
                data = bytearray()
                while not data.endswith(b"\n"):
                    block = self.pipe.recv(8192)
                    if not block or len(data) + len(block) > 100000:
                        raise OSError("Invalid desktop key reply")
                    data.extend(block)
                value = json.loads(data)
            except (OSError, ValueError):
                self.pipe.close()
                raise RuntimeError("Desktop credentials unavailable") from None
            if not isinstance(value, bool if check else str):
                raise RuntimeError("Desktop key storage unavailable")
            return value

    def service(self, name: str) -> str:
        # No generic environment lookup on the pipe. Only these dedicated
        # service references, never a model or deployment bootstrap alias.
        value = self.exchange("service " + name)
        if value:
            return value
        if self.service_values is None:
            from ..runtime.env_file import load_env_file
            data: dict[str, str] = {}
            path = Path(os.environ.get("TCODE_ENV_FILE", ""))
            if path.is_absolute() and (path.name == "desktop.env" or os.environ.get("TCODE_DESKTOP_ENV_FILE")):
                load_env_file(data, path)
            self.service_values = {k: v for k, v in data.items()
                                   if any(allowed.fullmatch(k) for allowed in _service_names.values())}
        return self.service_values.get(name, "")


_service_names = {
    "artifact": re.compile(r"TMCP_SERVICE_API_TOKEN|(?:[A-Z][A-Z0-9_]{0,48}_)?ARTIFACT(?:_[A-Z0-9_]{1,64})?_TOKEN"),
    "transcription": re.compile("TCODE_GROQ_API_KEY"),
    "plugin": re.compile(r"TCODE_PLUGIN_TOKEN_[A-Z0-9_]{1,64}"),
}


def service_credential(purpose: str, name: str) -> str:
    """Keep Web/CLI configuration intact. On L never resolve a cross-purpose reference."""
    if os.environ.get("TCODE_DESKTOP_MANAGED") != "1":
        return os.environ.get(name, "")
    if purpose != "plugin" and name.startswith("TCODE_PLUGIN_TOKEN_"):
        return ""
    if not _service_names[purpose].fullmatch(name):
        return ""
    return _channel.service(name) if _channel else os.environ.get(name, "")


_channel: DesktopKeyChannel | None = None


def use_desktop_channel(fd: int | None) -> None:
    global _channel
    if _channel is not None:
        _channel.pipe.close()
    _channel = DesktopKeyChannel(fd) if fd is not None else None
    _desktop_keys.clear()


def has_model_key(name: str, service: dict) -> bool:
    return _channel.lookup(name, service, check=True) if _channel else bool(model_key(name))


def model_key(name: str, *, base_url: str = "") -> str:
    if _channel and _desktop_name.fullmatch(name):
        # A stale model snapshot must never receive a replacement credential
        # for a different endpoint. Only the desktop service editor owns this map.
        root = os.environ.get("TCODE_CONFIG_ROOT", "")
        try:
            sid = name[len("TCODE_DESKTOP_MODEL_"):-4].lower().replace("_", "-")
            path = Path(root) / "tcode.json"
            if not root or not path.is_absolute() or path.resolve() != path or path.stat().st_nlink != 1:
                raise ValueError
            row = json.loads(path.read_bytes())["desktop_model_services"][sid]
            expected = row["base_url"].rstrip("/")
            allowed = {expected}
            if row["protocol"] == "ollama" and row["kind"] == "chat" and not expected.endswith("/v1"):
                allowed.add(expected + "/v1")
            if row["id"] != sid or not base_url or base_url.rstrip("/") not in allowed:
                raise ValueError
        except (KeyError, OSError, TypeError, AttributeError, ValueError) as exc:
            raise PermissionError("Desktop model service changed") from exc
        return _channel.lookup(name, row, check=False)
    return _desktop_keys.get(name, os.environ.get(name, ""))


def resolve_option_value(options: dict[str, Any], *names: str, default: str = "") -> str:
    """Resolve an option value, including env-backed forms."""

    def lookup(key, option):
        if option.lower() not in {"apikey", "api_key"}:
            return os.getenv(key)
        base = resolve_option_value(options, "baseURL", "base_url") if _channel and _desktop_name.fullmatch(key) else ""
        return model_key(key, base_url=base)

    for name in names:
        env_name = str(options.get(f"{name}Env") or options.get(f"{name}_env") or "").strip()
        if env_name:
            value = lookup(env_name, name)
            resolved = str(value or "").strip()
            if resolved:
                return resolved
            # Compatibility for existing configs that accidentally placed the
            # literal API key in apiKeyEnv instead of the environment variable name.
            if name.lower() in {"apikey", "api_key"} and env_name.lower().startswith(("sk-", "ak-")):
                return env_name

    for name in names:
        value = options.get(name)
        if value in (None, ""):
            continue
        text = str(value).strip()
        match = _ENV_VALUE_RE.match(text)
        if match or text.lower().startswith("env:"):
            env_name = match.group(1) if match else text[4:].strip()
            value = lookup(env_name, name)
            return str(value or "").strip()
        return text

    return default
