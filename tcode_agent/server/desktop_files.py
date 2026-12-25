"""Trusted desktop selection, short-lived decisions and delivery to the reviewed project only."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import secrets
import sqlite3
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from ..artifact_sdk import sdk
from ..maintenance.runtime import current
from ..providers import site
from . import desktop_drafts, project_files, project_roots, workdirs
from .auth import require_current_user

router = APIRouter()
ERRORS = {
    "credential_expired": "登录已过期，请重新登录原站点",
    "context_stale": "同名文件已存在或授权有变化，请刷新后核对，也可以另存为",
    "not_found": "本站没有启用个人文件，或文件已不可用",
    "authorization_revoked": "本站文件权限已失效",
    "too_large": "文件超过站点限制",
    "quota_exceeded": "站点剩余空间不足",
    "rate_limited": "站点繁忙，请稍后再试",
}


class Source(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    site: str = Field(min_length=1, max_length=120)
    binding: str = Field(pattern="^[a-f0-9]{64}$")


class Action(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal["sites", "open", "list", "stat", "upload", "save", "delete", "confirm", "progress", "cancel"]
    workspace_id: str = Field(min_length=1, max_length=160)
    target: Source | None = None
    channel: str = Field(default="", max_length=64)
    offset: int = Field(default=0, ge=0)
    ref: dict[str, str] | None = None
    member: int = Field(default=0, ge=0, le=1023)
    file: str = Field(default="", max_length=1024)
    label: str = Field(default="", max_length=256)
    root: str = Field(default="", max_length=160)
    ticket: str = Field(default="", max_length=64)


def _assert(ok, message="原项目、账号或文件已改变，请重新选择"):
    if not ok:
        raise HTTPException(409, message)


@dataclass
class Project:
    owner: workdirs.WorkspaceContext
    directory: Path
    generation: int
    device: int
    inode: int
    inventory: dict | None

    @classmethod
    def get(cls, owner):
        from ..desktop_scope import scope
        control = current()
        _assert(control and control.scope.get("desktop") == "committed"
                and (owner.tenant_id, owner.user_id) == ("local", "local-" + control.state["instance_id"]))
        root = str(control.root)
        state = workdirs.workspace_state(root, owner)
        _assert(state and state["status"] == "active")
        directory = workdirs.resolve_user_workdir_path(
            root, owner.workspace_id, tenant_id=owner.tenant_id, user_id=owner.user_id)
        _assert(scope(directory)["generation"] == state["generation"])
        info = directory.lstat()
        _assert(not directory.is_symlink() and directory.is_dir())
        return cls(owner, directory, state["generation"], info.st_dev, info.st_ino,
                   project_roots.inventory(root, owner))

    def validate(self):
        _assert(self.get(self.owner) == self)

    def targets(self):
        if self.inventory and self.inventory["roots"]:
            roots = [r for r in self.inventory["roots"] if r["access"] == "rw"]
            names = [Path(row["path"]).name for row in roots]
            return [{"id": row["root_id"], "label": row["path"] if names.count(name) > 1 else name}
                    for row, name in zip(roots, names)]
        return [{"id": "", "label": self.owner.workspace_id + "/upload"}]

    def local(self, path, *, write=False):
        _assert(path and not path.startswith(("/", "\\")) and "\\" not in path)
        if path.startswith("@roots/"):
            _assert(self.inventory)
            return project_roots.resolve(self.inventory, path, write=write)
        # An old external alias can never become an implicit local filename.
        _assert(not path.startswith("@") and (not self.inventory or not self.inventory["roots"]
                or project_roots.attachment_path(path)))
        if write:
            _assert(path.startswith("upload/") and path.count("/") == 1)
        return {"path": str(self.directory), "device": self.device, "inode": self.inode}, path


def _file_version(fd):
    info = os.fstat(fd)
    _assert(info.st_nlink == 1)
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _describe(project, source, limit):
    from tcode_artifacts.space import SEGMENT
    grant, rel = project.local(source)
    h, parts = hashlib.sha256(), []
    with project_files.opened(grant, rel) as fd:
        version = _file_version(fd)
        _assert(version[2] <= min(limit, 64 * 1024**2), "文件超过上传限制")
        while block := os.read(fd, SEGMENT):
            _assert(_file_version(fd) == version)
            h.update(block)
            parts.append(hashlib.sha256(block).hexdigest())
        _assert(_file_version(fd) == version)
    return version, h.hexdigest(), parts


@dataclass
class Decision:
    project: Project
    request: Action
    channel: dict
    label: str
    plan: dict
    version: tuple = ()
    parts: tuple = ()
    transferred: int = 0
    cancelled: bool = False
    started: bool = False
    expires: float = 0

    def check(self):
        _assert(not self.cancelled, "传输已取消")
        self.project.validate()

    def destination(self):
        return ("@roots/" + self.request.root if self.request.root else "upload") + "/" + self.label

    def signature(self):
        from tcode_artifacts.space import fingerprint
        p, a = self.project, self.request
        return fingerprint(p.owner.tenant_id, p.owner.user_id, p.owner.workspace_id, p.generation,
                           p.device, p.inode, p.inventory, a.target.model_dump(), a.channel, a.action,
                           a.file, a.ref, a.member, a.root, self.label, self.plan, self.version)


def _copy_scope(project, ref):
    from tcode_artifacts.space import fingerprint
    # The version includes immutable site, subject, service, object and manifest.
    p = project
    return fingerprint(p.owner.tenant_id, p.owner.user_id, p.owner.workspace_id, p.generation,
                       p.device, p.inode, p.inventory, ref)


def _copies(project, info, *, verify=False):
    scope = _copy_scope(project, info["ref"])
    with project_roots.database(str(current().root)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='desktop_file_copies'").fetchone():
            return {}
        rows = db.execute("""SELECT c.member,c.destination,d.state FROM desktop_file_copies c
            JOIN desktop_file_delivery d ON c.signature=d.signature WHERE c.scope=? ORDER BY c.rowid""",
            (scope,)).fetchall()
    result = {}
    for index, path, state in rows:
        if result.get(index) == "delivered":
            continue
        if state == "delivered" and verify:
            member = _member(info, index)
            try:
                version, checksum, _ = _describe(project, path, member["size"])
                if checksum != member["sha256"] or version[2] != member["size"]:
                    state = "changed"
            except (HTTPException, OSError, ValueError):
                state = "changed"
        result[index] = state
    return result


def local_dependencies(workspace):
    """Use the manifest and matching local receipts, never remote success or arbitrary paths."""
    from ..artifact_delivery import manifest_only
    delivery = workspace["site_delivery"]
    manifest_only(delivery)
    info = delivery["receipt"]
    required = workspace.get("required_members", list(range(info["count"])))
    if not isinstance(required, list) or not required or any(
        type(i) is not int or i < 0 or i >= info["count"] for i in required
    ):
        return False
    owner = workdirs.WorkspaceContext(workspace["tenant_id"], workspace["user_id"], workspace["workspace_id"])
    project = Project.get(owner)
    _assert(project.generation == workspace["generation"])
    copies = _copies(project, info, verify=True)
    project.validate()
    return all(copies.get(i) == "delivered" for i in required)


def _record(decision, state):
    """Only selected operations produce local receipts. Never cache a remote list or credentials."""
    signature = decision.signature()
    with project_roots.database(str(current().root)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS desktop_file_delivery (
            signature TEXT PRIMARY KEY, operation TEXT NOT NULL, state TEXT NOT NULL)""")
        row = db.execute("SELECT operation,state FROM desktop_file_delivery WHERE signature=?", (signature,)).fetchone()
        operation = row[0] if row and row[1] != "delivered" else secrets.token_hex(32)
        db.execute("INSERT OR REPLACE INTO desktop_file_delivery VALUES (?,?,?)", (signature, operation, state))
        if decision.request.action == "save":
            db.execute("""CREATE TABLE IF NOT EXISTS desktop_file_copies (
                signature TEXT PRIMARY KEY, scope TEXT NOT NULL, member INTEGER NOT NULL, destination TEXT NOT NULL)""")
            db.execute("INSERT OR REPLACE INTO desktop_file_copies VALUES (?,?,?,?)",
                       (signature, _copy_scope(decision.project, decision.request.ref), decision.request.member,
                        decision.destination()))
        return operation


async def _remote(target, op, params, *, data=None):
    from tcode_artifacts.space import part_header
    extra = {} if data is None else {"fragment": part_header(params)}
    body = params if data is None else base64.b64encode(data).decode("ascii")
    return await site.call("file", target=target.model_dump(), op=op, body=body, **extra)


async def _open(request):
    from tcode_artifacts.space import digest, key, number
    _assert(request.target)
    info = await _remote(request.target, "open", {})
    key(info["service_id"])
    digest(info["space_id"])
    digest(info["binding"])
    number(info["limit"])
    _assert(request.action == "open" or request.channel == info["binding"])
    return info


async def _info(request, channel):
    from tcode_artifacts.space import inspect_receipt
    data = await _remote(request.target, "stat", {"binding": request.channel, "ref": request.ref})
    inspect_receipt(data, channel["service_id"], channel["space_id"])
    _assert(request.ref == data["ref"])
    return data


def _member(info, index):
    _assert(index < info["count"])
    return info["manifest"]["files"][index]


async def _prepare(project, action, channel):
    from tcode_artifacts.space import name
    if action.action == "upload":
        label = name(action.label or action.file.split("/")[-1], leaf=True)
        version, checksum, parts = await asyncio.to_thread(_describe, project, action.file, channel["limit"])
        plan = {"kind": "artifact", "name": label, "files": [
            {"relative_path": label, "size": version[2], "sha256": checksum}]}
        return Decision(project, action, channel, label, plan, version, tuple(parts)), version[2]
    info = await _info(action, channel)
    if action.action == "delete":
        return Decision(project, action, channel, info["manifest"]["name"], info), info["size"]
    member = _member(info, action.member)
    label = name(action.label or member["relative_path"].split("/")[-1], leaf=True)
    _assert(action.root in {r["id"] for r in project.targets()}, "请选择可写的本机目录")
    decision = Decision(project, action, channel, label, info)
    _assert(member["size"] <= 64 * 1024**2, "超过本机单文件限制")
    decision.version = await asyncio.to_thread(_available, decision, reuse=True) or ()
    return decision, member["size"]


def _verified_copy(decision):
    """A matching name or digest alone does not identify a previously authorized save."""
    a = decision.request
    with project_roots.database(str(current().root)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='desktop_file_copies'").fetchone():
            return None
        saved = db.execute("""SELECT 1 FROM desktop_file_copies c
            JOIN desktop_file_delivery d ON c.signature=d.signature
            WHERE c.scope=? AND c.member=? AND c.destination=? AND d.state='delivered' LIMIT 1""",
            (_copy_scope(decision.project, a.ref), a.member, decision.destination())).fetchone()
    if saved:
        member = _member(decision.plan, a.member)
        try:
            version, checksum, _ = _describe(decision.project, decision.destination(), member["size"])
        except (OSError, HTTPException, ValueError):
            return None
        if version[2] == member["size"] and checksum == member["sha256"]:
            return version
    return None


def _available(decision, *, reuse=False):
    grant, rel = decision.project.local(decision.destination(), write=True)
    with project_files.opened(grant, "", directory=True) as fd:
        if "/" in rel:
            try:
                parent = os.stat("upload", dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                return
            import stat
            _assert(stat.S_ISDIR(parent.st_mode))
        if os.path.lexists(Path(grant["path"]) / rel):
            if reuse:
                version = _verified_copy(decision)
                if version:
                    return version
            raise HTTPException(409, "本机有同名文件，请换一个名字另存")


async def _deliver(target, channel, manifest, operation, read, check, progress, *, picked=False):
    """Project uploads and explicitly picked bytes share the same SDK transfer."""
    from tcode_artifacts.space import SEGMENT, inspect_receipt
    info = {"id": operation, "binding": channel["binding"]}
    check()
    status = await _remote(target, "reserve", {**info, "manifest": manifest})
    if picked:
        # Reuse an interrupted selection, but never resurrect a deleted version.
        for _ in range(32):
            if status["state"] not in ("deleted", "abandoned"):
                break
            check()
            operation = info["id"] = hashlib.sha256(operation.encode()).hexdigest()
            status = await _remote(target, "reserve", {**info, "manifest": manifest})
    if status["state"] == "receiving":
        offset = status["received"][0]
        length = manifest["files"][0]["size"]
        _assert(type(offset) is int and 0 <= offset <= length and (offset == length or offset % SEGMENT == 0))
        while offset < length:
            check()
            block = await read(offset)
            _assert(len(block) == min(SEGMENT, length - offset))
            reply = await _remote(target, "part", {**info, "index": 0, "offset": offset}, data=block)
            offset += len(block)
            _assert(reply["received"] == offset)
            progress(offset)
        check()
        status = await _remote(target, "seal", info)
    inspect_receipt(status, channel["service_id"], channel["space_id"])
    _assert(status["id"] == operation and status["manifest"] == manifest)
    return status["ref"]


async def _upload(decision, operation):
    from tcode_artifacts.space import SEGMENT
    a = decision.request
    grant, rel = decision.project.local(a.file)
    with project_files.opened(grant, rel) as fd:
        def check():
            decision.check()
            _assert(_file_version(fd) == decision.version)
            with project_files.opened(grant, rel) as latest:
                _assert(_file_version(latest) == decision.version)

        async def read(offset):
            block = os.pread(fd, min(SEGMENT, decision.version[2] - offset), offset)
            _assert(hashlib.sha256(block).hexdigest() == decision.parts[offset // SEGMENT])
            return block

        return await _deliver(a.target, decision.channel, decision.plan, operation, read, check,
                              lambda n: setattr(decision, "transferred", n))


@router.post("/space/picked")
async def upload_picked(request: Request, response: Response):
    """Only bytes chosen in the trusted desktop window. No local project paths."""
    from starlette.datastructures import UploadFile
    desktop_drafts.trusted_window(request)
    require_current_user(request)
    response.headers["Cache-Control"] = "private, no-store"
    length = request.headers.get("content-length", "")
    if not length.isdecimal() or len(length) > 9 or int(length) > 64 * 1024**2 + 16384:
        raise HTTPException(413, "附件过大")
    try:
        sdk()
    except ImportError:
        raise HTTPException(503, "本机文件组件不可用") from None
    from tcode_artifacts.space import SEGMENT, Problem, fingerprint, name
    try:
        async with request.form(max_files=1, max_fields=1) as form:
            source = form.get("file")
            destination = form.get("target")
            _assert(isinstance(source, UploadFile) and isinstance(destination, str) and len(destination) < 1024)
            target = Source.model_validate_json(destination)
            label = name(source.filename, leaf=True)
            channel = await _open(Action(action="open", target=target, workspace_id="picked"))
            _assert("reserve" in channel["actions"], "本站未授权上传")
            _assert(source.size and 0 < source.size <= min(channel["limit"], 64 * 1024**2))
            sha = hashlib.sha256()
            while block := await source.read(SEGMENT):
                sha.update(block)
            manifest = {"kind": "artifact", "name": label, "files": [
                {"relative_path": label, "size": source.size, "sha256": sha.hexdigest()}]}
            operation = fingerprint("picked-v1", target.model_dump(), channel["binding"], manifest)

            async def read(offset):
                _assert(not await request.is_disconnected(), "上传已取消")
                await source.seek(offset)
                return await source.read(SEGMENT)

            _assert(not await request.is_disconnected(), "上传已取消")
            ref = await _deliver(target, channel, manifest, operation, read, lambda: None, lambda n: None, picked=True)
            return {"ref": ref, "object_id": ref["artifact_id"], "name": label, "size": source.size, "count": 1}
    except site.InferenceError as exc:
        raise HTTPException(409, ERRORS.get(exc.code, "未能确认文件，请核对原站点")) from None
    except (Problem, KeyError, TypeError, ValueError, OSError, IndexError):
        raise HTTPException(409, "文件或站点已变化，请重新选择") from None


def _install(decision, stream, checksum):
    from ..runtime.sandbox.macos_native import publish_file

    decision.check()
    grant, rel = decision.project.local(decision.destination(), write=True)
    stream.seek(0)
    if decision.request.root:
        with project_files.publication_guard(str(current().root), decision.project.owner, grant) as check:
            def before():
                _assert(not decision.cancelled, "已取消保存")
                check()
            with project_files.opened(grant, "", directory=True) as directory:
                publish_file(directory, rel, stream, source_sha256=checksum, before_publish=before)
    else:
        with workdirs._WORKSPACE_MUTATION_LOCK, project_files.opened(grant, "", directory=True) as directory:
            publish_file(directory, rel, stream, source_sha256=checksum, before_publish=decision.check)


async def _save(decision):
    from tcode_artifacts.space import SEGMENT
    a = decision.request
    member = _member(decision.plan, a.member)
    params = {"binding": a.channel, "ref": a.ref}
    _available(decision)
    with tempfile.TemporaryFile(mode="w+b") as output:
        h, size = hashlib.sha256(), member["size"]
        # Empty files still require a valid read grant.
        while True:
            decision.check()
            offset = output.tell()
            reply = await _remote(a.target, "read", {**params, "index": a.member, "offset": offset})
            block = base64.b64decode(reply["data"], validate=True)
            _assert(len(block) == min(SEGMENT, size - offset), "文件长度不符，未保存")
            h.update(block)
            output.write(block)
            decision.transferred = output.tell()
            if output.tell() == size:
                break
        _assert(h.hexdigest() == member["sha256"], "文件校验未通过，未保存")
        decision.check()
        _assert((await _remote(a.target, "verify", params))["valid"] is True)
        await asyncio.to_thread(_install, decision, output, member["sha256"])


async def _execute(decision, request):
    a = decision.request
    decision.check()
    _assert(await _open(a) == decision.channel)
    decision.check()
    _assert(not await request.is_disconnected())
    if a.action == "save" and decision.version:
        # Never fall back to a download or invalidate the original receipt on a race.
        valid = await _remote(a.target, "verify", {"binding": a.channel, "ref": a.ref})
        _assert(valid["valid"] is True)
        decision.check()
        _assert(await asyncio.to_thread(_verified_copy, decision) == decision.version,
                "本机文件已变化，请重新核对或另存")
        decision.check()
        return {"ref": a.ref, "label": decision.label, "state": "delivered", "reused": True}
    operation = _record(decision, "selected")
    try:
        ref = a.ref
        if a.action == "delete":
            result = await _remote(a.target, "delete", {"binding": a.channel, "ref": a.ref})
            _assert(result["state"] == "deleted")
        elif a.action == "upload":
            ref = await _upload(decision, operation)
        else:
            await _save(decision)
        _record(decision, "delivered")
        return {"ref": ref, "label": decision.label, "state": "delivered"}
    except BaseException:
        _record(decision, "interrupted")
        raise


async def _watch(request, decision):
    while not decision.cancelled:
        await asyncio.sleep(0.15)
        if await request.is_disconnected():
            decision.cancelled = True


async def _action(request, a, owner):
    project = Project.get(owner)
    if a.action == "sites":
        return {"sites": await site.call("file-sites") if site.available() else []}
    now = time.monotonic()
    tickets = getattr(request.app.state, "file_tickets", None)
    if tickets is None:
        tickets = request.app.state.file_tickets = {}
    for token, entry in list(tickets.items()):
        if not entry.started and entry.expires <= now:
            tickets.pop(token)
    if a.action in ("confirm", "progress", "cancel"):
        pending = tickets.get(a.ticket)
        _assert(pending and pending.project == project and pending.request.target == a.target
                and pending.request.channel == a.channel, "确认已过期，请重新选择文件")
        if a.action == "cancel":
            pending.cancelled = True
            if not pending.started:
                tickets.pop(a.ticket)
            return {"state": "cancelled"}
        if a.action == "progress":
            return {"transferred": pending.transferred}
        _assert(not pending.started and not pending.cancelled, "此操作已处理")
        _assert(not any(x.started and x.signature() == pending.signature() for x in tickets.values()),
                "正在传输该文件")
        pending.started = True
        watcher = asyncio.create_task(_watch(request, pending))
        try:
            return await _execute(pending, request)
        finally:
            watcher.cancel()
            tickets.pop(a.ticket, None)
    info = await _open(a)
    if a.action == "open":
        return {**info, "roots": project.targets()}
    if a.action == "list":
        return await _remote(a.target, "list", {"binding": a.channel, "offset": a.offset})
    if a.action == "stat":
        entry = await _info(a, info)
        return {**entry, "copies": _copies(project, entry)}
    permission = {"save": "read", "upload": "reserve", "delete": "delete"}[a.action]
    _assert(permission in info["actions"], "没有此项文件权限")
    pending, size = await _prepare(project, a, info)
    pending.check()
    _assert(len(tickets) < 32, "请先处理已有的传输")
    ticket = secrets.token_hex(32)
    pending.expires = time.monotonic() + 300
    tickets[ticket] = pending
    return {"ticket": ticket, "size": size, "label": pending.label,
            "reuse": a.action == "save" and bool(pending.version)}


@router.post("/space")
async def desktop_space(request: Request, payload: Action, response: Response):
    desktop_drafts.trusted_window(request)
    user = require_current_user(request)
    response.headers["Cache-Control"] = "private, no-store"
    a = payload
    owner = workdirs.WorkspaceContext(user.tenant_id, user.user_id, a.workspace_id)
    _assert(workdirs.sanitize_workdir_name(a.workspace_id) == a.workspace_id)
    try:
        sdk()
    except ImportError:
        if a.action == "sites":
            return {"sites": []}
        raise HTTPException(503, "本机文件组件不可用") from None
    from tcode_artifacts.space import Problem
    try:
        return await _action(request, a, owner)
    except site.InferenceError as exc:
        status = 409 if exc.code == "context_stale" else 503
        raise HTTPException(status, ERRORS.get(exc.code, "站点连接中断，刷新后可继续操作")) from None
    except Problem as exc:
        raise HTTPException(exc.status, "请检查文件名、站点和文件版本") from None
    except (OSError, sqlite3.Error, KeyError, IndexError, ValueError, TypeError):
        raise HTTPException(409, "文件或项目已变化，请刷新后重试。原文件会保留") from None
