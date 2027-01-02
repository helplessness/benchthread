"""In-process hints about committed research data. A hint never grants access.

Writers may be worker threads, or a CLI with no server. The scheduler only
receives identifiers. The authority for recovery remains in the existing stores.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from threading import Lock

logger = logging.getLogger(__name__)
_lock = Lock()
_listeners = frozenset()


@dataclass(frozen=True, slots=True)
class Change:
    kind: str
    scope: tuple[str, ...] = ()
    version: str = ""
    workdir: str = ""
    root: str = ""


def listen(callback):
    global _listeners
    with _lock:
        _listeners = _listeners | {callback}

    def close():
        global _listeners
        with _lock:
            _listeners = _listeners - {callback}

    return close


def listening():
    return bool(_listeners)


def emit(kind, scope=(), version="", *, workdir="", root=""):
    if not _listeners:
        return
    change = Change(kind, tuple(scope), str(version), str(workdir or ""), str(root or ""))
    for callback in _listeners:
        try:
            callback(change)
        except Exception:  # noqa: BLE001 - a listener must not invalidate the committed transaction
            # A lost hint is recoverable. Never turn a committed write into
            # a reported failure which might cause a duplicate submission.
            logger.warning("科研状态已保存，等待下次核对")


def stage(db, kind, scope, version=""):
    """Join a DecisionStore / ControlStore transaction. Rollback drops all hints."""
    if not _listeners or not hasattr(db, "__dict__"):
        return
    db.__dict__.setdefault("_research_hints", {})[(kind, tuple(scope))] = version


def committed(db, *, workdir="", root=""):
    for (kind, scope), version in getattr(db, "_research_hints", {}).items():
        emit(kind, scope, version, workdir=workdir, root=root)
