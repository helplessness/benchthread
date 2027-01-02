"""Read data from installation-owned packages. Never import workspace plugin code."""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

LEGACY_WORKFLOWS = json.loads((Path(__file__).parents[1] / "protocol" / "legacy_workflows.json").read_bytes())
_SHIPPED = frozenset(json.loads(Path(__file__).with_name("bundled.json").read_bytes()))
_ROOT = Path(__file__).resolve().parents[2] / "plugins"


def namespace(name):
    if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,95}", name):
        raise ValueError("Invalid package ID")
    return name.replace("-", "_")


def package_root(name):
    if namespace(name) not in _SHIPPED or _ROOT.is_symlink():
        raise ValueError("Not a shipped package")
    root = _ROOT / namespace(name)
    manifest = root / "plugin.json"
    if (root.is_symlink() or manifest.is_symlink() or not manifest.is_file()
            or json.loads(manifest.read_bytes()).get("name") != name):
        raise ValueError("Package is not installed")
    return root


@lru_cache(maxsize=1)
def installed():
    """Small, static declaration files only, independent of plugin execution."""
    profiles = {}
    for folder in sorted(_SHIPPED):
        path = _ROOT / folder / "extensions.json"
        if not path.is_file() or path.is_symlink() or path.parent.is_symlink() or path.stat().st_size > 256_000:
            continue
        data = json.loads(path.read_bytes())
        name = data["plugin"]
        if data.get("version") != 1 or path.parent != package_root(name) or name in profiles:
            raise ValueError("Invalid extension declaration")
        profiles[name] = data
    return profiles


def contributions(key):
    for name, data in installed().items():
        if key in data:
            yield name, data[key]


def run_directory(root, source):
    return Path(root) / ".tcode" / "plugins" / namespace(source) / "runs"


def run_document(root, source, identifier, filename, *, limit=2_000_000):
    """Read one bounded JSON record in the plugin's owner-scoped run namespace."""
    import os
    from ..server.managed_files import opened

    if (not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", identifier)
            or not isinstance(filename, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,120}\.json", filename)):
        raise ValueError("Invalid run record")
    root = Path(root)
    path = run_directory(root, source) / identifier / filename
    from fastapi import HTTPException
    from hashlib import sha256
    try:
        with opened(root, path) as stream:
            if os.fstat(stream.fileno()).st_nlink != 1:
                raise ValueError("Invalid record identity")
            data = stream.read(limit + 1)
    except HTTPException as exc:
        raise OSError("Record unavailable") from exc
    if len(data) > limit:
        raise ValueError("Record too large")
    def reject_number(_):
        raise ValueError("Non-finite number")
    record = json.loads(data, parse_constant=reject_number)
    if not isinstance(record, dict):
        raise ValueError("Invalid record type")
    return record, sha256(data).hexdigest()


def run_record(root, source, identifier, filename):
    return run_document(root, source, identifier, filename)[0]


def lookup(key, name, default=None):
    """Mapping values are declarations, never an alternative to tool admission."""
    for _, mapping in contributions(key):
        if name in mapping:
            return mapping[name]
    return default


def package_file(source, relative):
    root = package_root(source)
    path = root / relative
    if not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(root):
        raise ValueError("Package file unavailable")
    return path
