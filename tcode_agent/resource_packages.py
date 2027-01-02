"""User-selected desktop imports. Ordinary Skill, plugin and workflow stores own the results."""
from __future__ import annotations

import base64
from contextlib import contextmanager
from hashlib import sha256
import json
from pathlib import Path
import re
import tempfile
from typing import Literal
from zipfile import ZipFile

from pydantic import BaseModel, ConfigDict, Field

from . import desktop_scope as desktop
from .atomic_storage import publish_directory
from .maintenance.paths import digest, read_json
from .plugins import package_install as plugins
from .runtime.workspace_registry import registry_workspace
from .skill import installer as skills
from .skill.manager import SkillManager
from .skill.site_catalog import package_digest
from .workflow import private_templates as templates
from .workflow.desktop_actions import writing


class Release(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["skill", "plugin", "workflow"]
    name: str = Field(pattern=r"^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}$")
    tag: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.+-]{0,47}$")
    digest: str = Field(pattern="^[a-f0-9]{64}$")
    previous: str = Field(default="", pattern="^(?:[a-f0-9]{64})?$")


def tree(path):
    return package_digest(path, max_bytes=plugins.MAX_UNPACKED_BYTES, max_files=plugins.MAX_PACKAGE_FILES)


def _installed(directory, release):
    if release.kind == "workflow":
        record = templates.record(directory, release.name)
        if record["deleted"]:
            return None
        tag = record["template"]["metadata"].get("distribution_version")
        if (not record["operation_id"].startswith("resource-") or record["source_draft_id"]
                or not tag or record["key"] != release.name):
            raise FileExistsError()
        return dict(digest=record["signature"], tag=tag)
    base = directory / ".tcode"
    if release.kind == "skill":
        if not skills.NAME_PATTERN.fullmatch(release.name):
            raise ValueError()
        folder = skills._install_root(str(directory), "workspace")
        path = skills._record_path(str(directory), "workspace")
    else:
        if not re.fullmatch("[a-z0-9][a-z0-9_-]{0,63}", release.name):
            raise ValueError()
        folder, path = base / "installed-plugins", base / "plugins.json"
    target = desktop.checked(folder / release.name)
    path = desktop.checked(path)
    config = read_json(path) if path.exists() else {}
    if release.kind == "skill":
        entry = config.get("skills", {}).get(release.name)
    else:
        matches = [p for p in config.get("plugins", []) if p.get("name") == release.name]
        if len(matches) > 1:
            raise FileExistsError()
        entry = matches[0] if matches else None
    if not target.exists() and not entry:
        return None
    origin = (entry or {}).get("distribution")
    if not origin or not target.is_dir() or tree(target) != origin["tree"]:
        raise FileExistsError()
    return origin


def inspect(directory, release):
    try:
        current = _installed(directory, release)
    except (FileExistsError, ValueError, KeyError):
        return {"state": "conflict"}
    if not current:
        return {"state": "new"}
    return {"state": "installed" if current["digest"] == release.digest else "update",
            "tag": current["tag"], "previous": current["digest"]}


@contextmanager
def register_directory(staged, target, release):
    """Caller owns both install and config locks. Never replace other or edited sources."""
    current = _installed(target.parents[2], release)
    if (current["digest"] if current else "") != release.previous:
        raise FileExistsError()
    origin = dict(tag=release.tag, digest=release.digest, tree=tree(staged))
    with publish_directory(staged, target, replace=bool(current)):
        yield origin


def unpack_skill(archive, root):
    with ZipFile(archive) as bundle:
        plugins._validate_import_members(bundle.infolist())
        for info in bundle.infolist():
            if ("\\" in info.filename or ".." in Path(info.filename).parts
                    or Path(info.filename).is_absolute() or ".git" in Path(info.filename).parts):
                raise ValueError("Unsafe skill package")
    source = skills._safe_extract(archive, root)
    name, _ = skills._validate_skill(source)
    info = SkillManager._parse_skill_file(str(source / "SKILL.md"))
    if not info or info.name != name or name != source.name or list(root.iterdir()) != [source]:
        raise ValueError("Invalid skill package")
    return source, info


def _workflow(directory, release, archive):
    value = json.loads(archive.read_bytes())
    template = templates.Registry.validate_payload(value)
    if (template.template_key != release.name
            or str(template.metadata.get("version") or "1") != release.tag):
        raise ValueError()
    old = templates.record(directory, release.name)
    value.setdefault("metadata", {})["distribution_version"] = release.tag
    # A new operation for each transition, including an explicit rollback.
    templates.commit(str(directory), key=release.name,
                     operation="resource-" + digest([old["version"], release.digest]),
                     signature=release.digest, expected=old["version"],
                     overwrite=not old["deleted"], template=value)


def apply(directory: Path, release: Release, encoded: str, generation: str):
    if len(encoded) > 4*((plugins.MAX_PACKAGE_BYTES+2)//3):
        raise ValueError()
    content = base64.b64decode(encoded, validate=True)
    if len(content) > plugins.MAX_PACKAGE_BYTES or sha256(content).hexdigest() != release.digest:
        raise ValueError()
    with tempfile.TemporaryDirectory(prefix="tcode-resource-") as folder, registry_workspace(directory):
        archive = Path(folder) / "package"
        archive.write_bytes(content)
        with writing(str(directory)) as owner:
            if digest(owner) != generation:
                raise FileExistsError()
            state = inspect(directory, release)
            if state["state"] == "installed":
                return
            if state["state"] == "conflict" or state.get("previous", "") != release.previous:
                raise FileExistsError()
            if release.kind == "workflow":
                _workflow(directory, release, archive)
            elif release.kind == "plugin":
                from .plugins.manager import PluginManager
                plugins.install_package(PluginManager(str(directory)), archive, release=release)
            else:
                root, info = unpack_skill(archive, Path(folder)/"source")
                if info.version != release.tag or info.name != release.name:
                    raise ValueError()
                skills.install_directory(root, str(directory), release=release)


async def desktop_action(directory, payload):
    import asyncio
    from zipfile import BadZipFile
    from fastapi import HTTPException
    from .maintenance.paths import Blocked

    try:
        if not desktop.local():
            raise HTTPException(403, "仅可安装到本机项目")
        if payload["action"] == "inspect":
            def listing():
                owner = desktop.scope(str(directory))
                rows = payload["items"]
                if not isinstance(rows, list) or len(rows) > 256:
                    raise ValueError()
                return dict(generation=digest(owner), states=[
                    inspect(directory, Release.model_validate(item)) for item in rows])
            return await asyncio.to_thread(listing)
        if payload["action"] != "install":
            raise ValueError()
        release = Release.model_validate(payload["item"])
        await asyncio.to_thread(apply, directory, release, payload["content"], payload["generation"])
        if release.kind == "skill":
            with registry_workspace(directory):
                await SkillManager.reload(workdir=str(directory))
        return {"installed": True}
    except FileExistsError:
        raise HTTPException(409, "项目或本地副本已变化，请刷新后核对") from None
    except (OSError, ValueError, Blocked, KeyError, TypeError, BadZipFile, RecursionError):
        raise HTTPException(409, "请检查资源包和本地版本，更新插件前请先卸载并停用相关目标") from None
