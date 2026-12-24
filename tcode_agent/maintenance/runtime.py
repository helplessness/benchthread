"""Shared startup and admission checks for the server, CLI and owned workers."""

from __future__ import annotations

import os
import signal
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator

from .guard import Control, owner_context
from .paths import Blocked, require_root

_active: Control | None = None
_stopping = False
_failed = False
_INHERITED = "TCODE_OWNER_FD"


def current() -> Control | None:
    owner = owner_context.get()
    return _active if owner is None or owner is _active else None


def status() -> dict:
    return _active.status() if _active else {"mode": "OFF", "admission": "closed"}


def foreground_allowed() -> bool:
    """Only a live full owner can admit an interactive project read."""
    owner = current()
    return bool(not _stopping and owner and owner.lease and owner.scope.get("profile") == "full"
                and owner.state.get("admission") == "normal")


def background_allowed() -> bool:
    # Async callbacks keep the context of the epoch which scheduled them.
    # They cannot inherit authority from the next lifespan.
    scoped = owner_context.get()
    if _stopping or (scoped is not None and scoped is not _active and (
        _active is not None or scoped.lease is None or scoped.state.get("admission") != "normal"
        or scoped.scope.get("profile") != "full" or scoped.scope.get("dirty")
    )):
        return False
    if os.environ.get("TCODE_SITE_ORIGIN") and os.environ.get("TCODE_DESKTOP_MANAGED") != "1":
        from ..server.site_policy import isolated
        if not isolated():
            return False
    if _active is not None:
        return _active.scope["profile"] == "full" and _active.state["admission"] == "normal"
    return os.environ.get("TCODE_SITE_PROFILE", "full") == "full"


def stop_admission(*, failed: bool = False) -> None:
    global _stopping, _failed
    if current():
        _stopping = True
        _failed |= failed


def orderly_shutdown() -> bool:
    """Uvicorn replays SIGTERM only after its lifespan shutdown."""
    return current() is not None and _stopping and not _failed


def _inherited(root: Path) -> Control:
    import fcntl

    control = Control(root)
    control.read()
    fd = int(os.environ[_INHERITED])
    if fd < 3 or not os.path.samestat(os.fstat(fd), control.lock.lstat()):
        raise Blocked("invalid_inheritance")
    # A separately opened descriptor must fail. Only the inherited open file
    # description shares the parent's exclusive flock. Env values are not proof.
    with control.lock.open("rb") as other:
        try:
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            raise Blocked("lease_released")
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    os.kill(control.scope["owner_pid"], 0)
    if (not control.scope["dirty"] or control.state["mode"] != "R4"
            or control.state["admission"] != "normal"
            or control._verify_paths()["locations"] != control.claim["targets"]["locations"]):
        raise Blocked("lease_inactive")
    control.fd = fd
    return control


def child_options(env: dict | None = None) -> dict:
    """Pass the lease only to cooperating workers, never to arbitrary tools."""
    if not current() or _active.fd is None or os.name == "nt":
        return {} if env is None else {"env": env}
    values = dict(os.environ if env is None else env)
    values[_INHERITED] = str(_active.fd)
    return {"env": values, "pass_fds": (_active.fd,)}


@contextmanager
def running(root: str | Path, *, worker: bool = False,
            desktop: Callable[[Control, bool], None] | None = None,
            prepare: Callable[[Control], None] | None = None) -> Iterator[Control]:
    """Do not leak a chat profile or runtime root into another lifespan."""
    keys = ("TCODE_WORKDIR", "TCODE_SITE_PROFILE", "TCODE_ASYNC_WATCHER_ENABLED",
            "TCODE_RESEARCH_ENABLED", "TCODE_COMPUTER_USE_ENABLED", "TCODE_AUTH_REQUIRED",
            "TCODE_ENTERPRISE_MODE")
    previous = {name: os.environ.get(name) for name in keys}
    try:
        with _running(root, worker=worker, desktop=desktop, prepare=prepare) as owner:
            yield owner
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


@contextmanager
def _running(root: str | Path, *, worker: bool, desktop=None, prepare=None) -> Iterator[Control]:
    global _active, _stopping, _failed
    if _active is not None:
        raise Blocked("already_running")
    path = require_root(root)
    env = os.environ
    requested = env.get("TCODE_SITE_PROFILE", "full")
    if requested not in {"full", "chat"}:
        raise Blocked("invalid_profile")
    env["TCODE_WORKDIR"] = str(path)
    _stopping = _failed = False
    inherited = _INHERITED in env and os.name != "nt"
    if desktop is not None and (inherited or worker):
        raise Blocked("desktop_owner_required")
    if worker and not inherited:
        raise Blocked("supervisor_required")
    from contextlib import nullcontext
    manager = nullcontext(_inherited(path)) if inherited else Control(path).hold(create=True, desktop=desktop is not None)
    with manager as control:
        if inherited:
            env.pop(_INHERITED)
        else:
            control.require_normal()
            if (desktop is not None) != ("desktop" in control.scope):
                raise Blocked("wrong_runtime_type")
            if control.scope.get("site_auth") and not env.get("TCODE_SITE_ORIGIN"):
                raise Blocked("site_origin_required")
            from ..session import preflight
            preflight.scan(str(path), boundary=control.scope.get("sessions"))
            profile = "chat" if "chat" in {requested, control.scope["profile"]} else "full"
            if prepare is not None:
                prepare(control)
            if desktop is not None:
                # No scheduler or business writes until the private parent handshake.
                desktop(control, profile == "full")
            control.change(
                dispatch_epoch=control.state["dispatch_epoch"] + 1,
                scope={"dirty": True, "owner_pid": os.getpid(), "profile": profile},
            )
        if control.scope["profile"] == "chat":
            env.update(TCODE_SITE_PROFILE="chat", TCODE_AUTH_REQUIRED="1",
                       TCODE_ENTERPRISE_MODE="1", TCODE_ASYNC_WATCHER_ENABLED="0",
                       TCODE_RESEARCH_ENABLED="false", TCODE_COMPUTER_USE_ENABLED="0")
        _active = control
        context = owner_context.set(control)
        clean = False
        try:
            if worker and not background_allowed():
                raise Blocked("workers_paused")
            yield control
            clean = True
        except SystemExit as exc:
            clean = exc.code in (None, 0, 128 + signal.SIGTERM)
            raise
        finally:
            owner_context.reset(context)
            _active = None
            _stopping = False
            if clean and not _failed and not inherited:
                sealed = preflight.seal(str(path), control.scope.get("sessions", {}))
                control.change(scope={"dirty": False, "owner_pid": None, "sessions": sealed})


def verify_epoch(epoch: int) -> None:
    if not _active or not background_allowed():
        raise Blocked("lease_inactive")
    if _active.read()["dispatch_epoch"] != epoch or not _active.scope["dirty"]:
        raise Blocked("stale_epoch")
    os.kill(_active.scope["owner_pid"], 0)


def inspection(root: str | Path, snapshot: str | None = None) -> None:
    import json
    from .snapshot import inspect_snapshot

    with Control(root).hold(inspect_only=True) as control:
        result = inspect_snapshot(control, snapshot)
        print(json.dumps(result, sort_keys=True))
