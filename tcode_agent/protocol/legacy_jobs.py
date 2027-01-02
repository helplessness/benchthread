"""Frozen compatibility data for pre-declaration jobs.

Only the shipped v1 resource is read. Neither workspace files nor remote
declarations can add a bridge permission or remove a desktop restriction.
New services use Job Protocol metadata and operator policy.
"""
from __future__ import annotations

import json
import os
from pathlib import Path


def _load():
    data = json.loads(Path(__file__).with_suffix(".json").read_bytes())
    if data["version"] != 1 or not isinstance(data["services"], dict):
        raise ValueError("Unsupported job compatibility resource")
    return data["services"]


_rows = _load()
# Local capabilities are not public Job Protocol targets. A matching name
# only ever denies a route, including attempts via a workspace alias.
LOCAL_CHANNEL_SERVERS = {row["local_channel"]: name for name, row in _rows.items() if row.get("local_channel")}

# Unstamped historical tool receipts only. Never used for discovery or dispatch.
RECORDED_OPERATIONS = {
    f"mcp_{service}_{tool}": op for service, row in _rows.items()
    for op, tool in row.get("recorded_operations", {}).items()
}
LEGACY_IDENTITY = frozenset(k for k, row in _rows.items() if row.get("argument_identity"))
PORTABLE = frozenset(k for k, row in _rows.items() if row.get("portable"))
CLAIMS = frozenset(k for k, row in _rows.items() if row.get("claims"))
ROOT_ONLY = {k: frozenset(row["root_only"]) for k, row in _rows.items() if "root_only" in row}
PUBLISHED_INPUT_TARGETS = frozenset((s, t) for s, row in _rows.items() for t in row.get("published", ()))
NATIVE_INPUT_FILES = {
    (s, t): tuple({"pointer": path, "kind": kind} for path, kind in files.items())
    for s, row in _rows.items() for t, files in row.get("legacy_files", {}).items()
}
# Unlike file/Run metadata this is a permission ceiling, never inferred from discovery.
BRIDGE_SERVERS = frozenset(s for s, row in _rows.items() if "bridge_allow" in row)
BRIDGE_METHODS = frozenset(f"{s}/{t}" for s in BRIDGE_SERVERS for t in _rows[s]["bridge_allow"])
_DESKTOP = frozenset(s for s, row in _rows.items() if "desktop_queue_only" in row)
_DESKTOP_METHODS = frozenset(
    t for s in _DESKTOP for t in (*_rows[s]["desktop_queue_only"], *_rows[s]["published"])
)


def uses_legacy_input_config(server: str, method: str) -> bool:
    """Only v1 methods recorded with argument-level identity used this envelope.

    A new method on an old service is not a v1 method. This lookup never
    authorizes a file, a route, or a call.
    """
    pair = (server.strip().lower(), method)
    return pair[0] in LEGACY_IDENTITY and (pair in PUBLISHED_INPUT_TARGETS or pair in NATIVE_INPUT_FILES)


def desktop_queue_only(name: str) -> bool:
    """A previously restricted installation cannot gain a direct route on upgrade."""
    return os.getenv("TCODE_DESKTOP_MANAGED") == "1" and name.lower() in _DESKTOP


def desktop_protected_method(name: str) -> bool:
    return os.getenv("TCODE_DESKTOP_MANAGED") == "1" and name in _DESKTOP_METHODS
