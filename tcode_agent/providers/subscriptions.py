"""Host-owned consent for desktop subscriptions. Discovery never calls an executable or reads a login."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
import time
from pathlib import Path
from typing import Any

from ..atomic_storage import atomic_write_json, file_transaction
from .base import ProviderRequestError
from .client_catalog import CLIENT_KINDS as CLIENTS, LOCAL_ENDPOINTS
from .client_routes import PICKABLE, PREFIX

GO = "opencode-go"
CODEX = "codex-chatgpt"
LOCAL = tuple(LOCAL_ENDPOINTS)
KINDS = (GO, CODEX, *LOCAL, *CLIENTS)
CLIENT_PROVIDERS = frozenset(PREFIX + k for k in CLIENTS)
PROVIDERS = frozenset((GO, CODEX, *LOCAL, *CLIENT_PROVIDERS))
PAUSED = "paused"
# Only Go has independent, verified background budgets or embeddings.
NO_AUXILIARY = (CODEX, *LOCAL, *CLIENTS, PAUSED)


class SubscriptionBlocked(ProviderRequestError):
    pass


def provider_id(source):
    return PREFIX + source if source in CLIENTS else source


def account_label(email, workspace=None):
    """Display-only, masked metadata. Never include tokens, raw ids or control characters."""
    import re
    visible = []
    if isinstance(email, str) and re.fullmatch(r"[\w.+-]{1,128}@[\w.-]{1,128}", email):
        visible.append(email[:1] + "•••@" + email.rsplit("@", 1)[1])
    if isinstance(workspace, str) and workspace.strip() and workspace.isprintable() and "@" not in workspace:
        visible.append(workspace.strip()[:60])
    return " · ".join(visible)


def desktop() -> bool:
    return os.environ.get("TCODE_DESKTOP_MANAGED") == "1"


def directory() -> Path | None:
    # A desktop has its own consent store. Never import a CLI automation grant.
    if desktop():
        if not (root := os.getenv("TCODE_CONFIG_ROOT")):
            return None
        folder = Path(root) / ".subscriptions"
    elif value := os.environ.get("TCODE_GO_PROFILE"):
        folder = Path(value)
    else:
        return None
    if not folder.is_absolute() or folder.is_symlink():
        raise SubscriptionBlocked("订阅目录必须是主机指定的独立绝对路径。")
    return folder


def read_state() -> dict:
    """One atomic selection across all tasks. Unreadable permissions never re-enable other providers."""
    folder = directory()
    if not desktop() or not folder:
        return {"version": 1, "selected": GO if folder else "", "grants": {}}
    path = folder / "profile.json"
    try:
        if path.is_symlink():
            raise ValueError
        state = json.loads(path.read_text(encoding="utf-8"))
        grants = state["grants"]
        selected = state["selected"]
        adapters = state.get("adapters", {})
        if (not isinstance(adapters, dict) or set(adapters) - PICKABLE
                or state["version"] != 1 or not isinstance(grants, dict) or set(grants) - set(KINDS)
                or not all(isinstance(value, dict) for value in grants.values())
                or selected not in ("", PAUSED) and selected not in grants):
            raise ValueError
        return state
    except FileNotFoundError:
        return {"version": 1, "selected": "", "grants": {}}
    except (ValueError, KeyError, TypeError, OSError):
        raise SubscriptionBlocked("无法核对本机订阅授权。已停止模型调用，请检查主机的订阅配置。") from None


def write_state(state: dict):
    """Called by the native administrator while holding profile.json's transaction lock."""
    if not desktop() or not (folder := directory()):
        raise SubscriptionBlocked("需要本机桌面授权。")
    atomic_write_json(folder / "profile.json", state)


def selected() -> str:
    return read_state()["selected"]


def active() -> bool:
    return bool(selected())


def require_normal():
    if active():
        raise SubscriptionBlocked("当前使用订阅。请在订阅与模型中明确切回我的模型后再操作。")


class _Paused:
    ref = ""

    @staticmethod
    def apply(config):
        config.update(model="", provider={}, vision_model="", embeddings={"enabled": False})
        for key in ("decision_model", "desktop_model_services", "desktop_embedding_default"):
            config.pop(key, None)


_PAUSED = _Paused()


def current_profile():
    kind = selected()
    if kind == PAUSED:
        return _PAUSED
    if kind == GO:
        from .go_profile import current_profile as current
    elif kind in LOCAL:
        from .local_subscription import current_profile as current
    elif kind in CLIENTS:
        from .client_subscription import current_profile as current
    elif kind == CODEX:
        from .codex_subscription import current_profile as current
    else:
        raise SubscriptionBlocked("尚未选择已授权的订阅。")
    return current()


def apply(config: dict[str, Any]):
    if active():
        current_profile().apply(config)


_inflight = set()


@contextmanager
def claim(profile):
    """Admit exactly one CLI step under the same lock as the desktop selection."""
    marker = object()
    folder = directory()
    if not folder:
        raise SubscriptionBlocked("未授权此订阅。")
    with file_transaction(folder / "profile.json"):
        if current_profile() != profile or (getattr(profile, "expires", None) and time.time() >= profile.expires):
            raise SubscriptionBlocked("当前订阅已变更或过期，请重新确认。")
        _inflight.add(marker)
    try:
        yield
    finally:
        _inflight.discard(marker)


def busy():
    return bool(_inflight)


def discovery():
    from .client_catalog import discover
    return {row["id"]: row["detected"] for row in discover()}
