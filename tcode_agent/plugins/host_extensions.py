"""First-party host extensions, pinned in the host distribution.

This is deliberately independent of plugin discovery. Plugin manifests,
configuration files, user packages and workspaces cannot add entries here.
An absent optional package exposes no extra tools. A changed implementation
is never executed, including via stale bytecode or a same-name import.
"""
from __future__ import annotations

import hashlib
import importlib.machinery
import importlib.util
import json
import threading
from pathlib import Path

from .packaged import package_file

_REGISTRY = json.loads(Path(__file__).with_suffix(".json").read_bytes())
_LOADED = {}
_LOCK = threading.RLock()


class _PinnedSource(importlib.machinery.SourceFileLoader):
    def get_code(self, fullname):
        data = self.get_data(self.path).replace(b"\r\n", b"\n")
        if hashlib.sha256(data).hexdigest() != _REGISTRY[fullname]["sha256"]:
            raise ImportError("Installed extension does not match the host release")
        return self.source_to_code(data, self.path)


def extension(slot):
    """Only the platform's fixed interface identifiers are accepted."""
    with _LOCK:
        if slot in _LOADED:
            return _LOADED[slot]
        record = _REGISTRY[slot]
        try:
            path = package_file(record["package"], record["file"])
        except (ValueError, OSError):
            return None
        loader = _PinnedSource(slot, str(path))
        spec = importlib.util.spec_from_loader(slot, loader)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        _LOADED[slot] = module
        return module


def run_extensions(domain=None):
    """A tool and its automatic run indexing have the same installation boundary."""
    from .packaged import installed

    for key, entry in _REGISTRY.items():
        if not entry.get("run_domain") or domain is not None and entry["run_domain"] != domain:
            continue
        profile = installed().get(entry["package"], {})
        if entry["tool"] not in profile.get("scoped_tools", {}):
            continue
        try:
            adapter = extension(key)
        except (ImportError, OSError):
            continue
        if adapter is not None:
            yield entry["tool"], adapter


def run_index(workspace):
    adapters = list(run_extensions(getattr(workspace, "domain", "")))
    return adapters[0][1] if len(adapters) == 1 else None
