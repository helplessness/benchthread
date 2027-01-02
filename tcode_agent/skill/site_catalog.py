"""Deployment-approved instruction packages for named sites.

The operator installs <root>/.tcode/site-skills/<source>/<name>/<version> and
publishes catalog.json. A workspace selection only narrows this set. No plugin,
home directory, executable action or unpinned version is implicitly trusted.
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
from pathlib import Path

import yaml

from .. import desktop_scope
from ..maintenance.paths import Blocked, digest, read_json
from ..runtime.workspace_registry import plugin_workspace

PART = re.compile(r"[a-z0-9][a-z0-9._-]{0,95}")
DENIED = (OSError, UnicodeError, LookupError, TypeError, ValueError, Blocked, sqlite3.Error, yaml.YAMLError)


def package_digest(directory: Path, *, max_bytes=16*1024*1024, max_files=256):
    """Digest every regular file as well as its relative name. Reject special files/links."""
    directory = desktop_scope.checked(directory)
    files = []
    total = 0
    for item in sorted(directory.rglob("*")):
        path = desktop_scope.checked(item)
        if path.is_dir():
            continue
        total += path.stat().st_size
        if total > max_bytes or len(files) >= max_files:
            raise ValueError("skill_package_limit")
        files.append([path.relative_to(directory).as_posix(), hashlib.sha256(path.read_bytes()).hexdigest()])
    return digest(files)


def _package(base, row, tenant):
    from .manager import SkillManager
    source, name, version = (row[k] for k in ("source", "id", "version"))
    if not all(isinstance(v, str) and PART.fullmatch(v) for v in (source, name, version)):
        return
    agents, tenants = row["agents"], row["tenants"]
    if (not isinstance(agents, list) or not isinstance(tenants, list) or tenant not in tenants
            or not agents or not all(PART.fullmatch(a) for a in agents)
            or row["capabilities"] != ["instructions"]):
        return
    folder = base / source / name / version
    if package_digest(folder) != row["sha256"]:
        return
    info = SkillManager._parse_skill_file(str(desktop_scope.checked(folder / "SKILL.md")))
    if (not info or info.name != name or info.version != version or info.actions
            or info.metadata.get("runtime") or package_digest(folder) != row["sha256"]):
        return
    info.source, info.source_kind = source, "approved"
    info.skill_id = "pkg-" + digest(row)
    info.metadata["approved_agents"] = agents
    info.metadata["package_sha256"] = row["sha256"]
    return info


def _owner(workdir):
    key = workdir or plugin_workspace.get()
    return desktop_scope.scope(key)


def approved(workdir=None):
    try:
        owner = _owner(workdir)
        base = desktop_scope.identity()[0] / ".tcode/site-skills"
        manifest = read_json(desktop_scope.checked(base / "catalog.json"))
        if manifest.get("version") != 1 or not isinstance(manifest.get("packages"), list):
            return []
        items = {}
        for row in manifest["packages"]:
            try:
                info = _package(base, row, owner["tenant_id"])
                if info:
                    items[info.skill_id] = info
            except DENIED:
                continue
        return list(items.values())
    except DENIED:
        return []


def _select(items, key):
    matches = [v for v in items if v.skill_id == key or v.name == key]
    return matches[0] if len(matches) == 1 else None


def lookup(key, workdir):
    return _select(approved(workdir), key)


def active(workdir=None, agent=""):
    from ..server import auth
    try:
        scope = digest(_owner(workdir))
        with auth._connect() as db:
            selected = db.execute("SELECT name,package,agent FROM site_skill_choices WHERE owner=?", (scope,)).fetchall()
        choices = {}
        for name, package, target in selected:
            if not agent or target == agent:
                choices.setdefault(name, set()).add((package, target))
        found = []
        for info in approved(workdir):
            selected = choices.get(info.name, set())
            if ({k for k, _ in selected} == {info.skill_id} and
                    all(t in info.metadata["approved_agents"] for _, t in selected)):
                found.append(info)
        return found
    except DENIED:
        return []


def current(key, workdir=None, agent=""):
    return _select(active(workdir, agent), key)


def select(package, agent, enabled, workdir):
    """An explicit selection pins one source/version per name/project, across agents."""
    from ..server.site_identity import principal, publish, require, transaction
    who = principal.get()
    require(who and not who.device)
    scope = digest(_owner(workdir))
    info = lookup(package, workdir)
    require(info and package == info.skill_id and agent in info.metadata["approved_agents"],
            409, "请核对已批准的来源、版本和适用 Agent")
    with transaction() as db:
        who.check(db)
        if enabled:
            db.execute("DELETE FROM site_skill_choices WHERE owner=? AND name=? AND package<>?",
                       (scope, info.name, package))
            db.execute("INSERT OR REPLACE INTO site_skill_choices VALUES (?,?,?,?)",
                       (scope, info.name, agent, package))
        else:
            db.execute("DELETE FROM site_skill_choices WHERE owner=? AND name=? AND agent=? AND package=?",
                       (scope, info.name, agent, package))
        publish(db, "skill_select" if enabled else "skill_disable", who.user.user_id, package)
    return bool(current(package, workdir, agent))
