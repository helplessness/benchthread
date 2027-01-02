"""Phone file handles are bound to a device, conversation, grant and file version.

No mobile endpoint accepts a host path, opens the desktop file API, or overwrites
a project file. Only an explicit send stages the selected inputs for the Agent.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import unicodedata
from pathlib import Path
from urllib.parse import unquote

from fastapi import HTTPException
from starlette.responses import JSONResponse, Response

from ...atomic_storage import rename_exclusive
from .. import project_files, workdirs
from ..desktop_files import Project, _file_version
from ..state import ServerState
from ..workspace_files import collect_user_visible_workspace_files
from .access import require
from .workspace import visible_text

MAX_BYTES = 25 * 1024 * 1024
STALE = "文件已更改或移走，请重新选择"
_BLOCKED = re.compile(
    r"^(?:authorized_keys|id_(?:rsa|ed25519|ecdsa|dsa).*|credentials.*|secrets?.*|"
    r".*(?:\.env|\.key|\.p12|\.pfx|\.pem|\.kdbx|\.keychain-db|\.sqlite3?|\.db|\.lock|\.log))$", re.I)
_UPLOAD_NAME = re.compile(r"^[0-9a-f]{12}--(.+)$")


def _name_ok(name):
    return (name and not name.startswith((".", "@", "~")) and name == name.strip()
            and not _BLOCKED.fullmatch(name) and name != "node_modules"
            and not any(c in '/\\:\x00' or unicodedata.category(c).startswith("C") for c in name)
            and visible_text(name) == name and len(name.encode()) <= 240)


def _mac(device, data):
    return hmac.digest(device.proof.encode(), device.focus.encode() + b"\x00" + data, "sha256")


def _handle(device, path, version, row):
    payload = json.dumps([path, version, row.get("grant_id", "")], ensure_ascii=False,
                         separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(_mac(device, payload) + payload).decode().rstrip("=")


def _root(project, path):
    if path.startswith("@roots/"):
        return project.local(path)
    return {"path": str(project.directory), "device": project.device, "inode": project.inode}, path


def _check(project, device, key, *, folder=False, read=False):
    require(isinstance(key, str) and re.fullmatch(r"[-\w]{48,3600}", key, re.ASCII), 409, STALE)
    signed = base64.urlsafe_b64decode(key + "=" * (-len(key) % 4))
    payload = signed[32:]
    require(hmac.compare_digest(signed[:32], _mac(device, payload)), 409, STALE)
    path, version, grant_id = json.loads(payload)
    row, rel = _root(project, path)
    require(row.get("grant_id", "") == grant_id, 409, STALE)
    if not path.startswith("@roots/"):
        require(not rel.startswith(("/", "@")) and all(_name_ok(p) for p in rel.split("/")), 409, STALE)
    with project_files.opened(row, rel, directory=folder) as fd:
        if folder:
            require(version == _folder_version(fd), 409, STALE)
            return path
        require(list(_file_version(fd)) == version, 409, STALE)
        require(version[2] <= MAX_BYTES, 413, "文件超过 25 MB，请在电脑上打开")
        if not read:
            return path, version[2]
        with os.fdopen(fd, "rb", closefd=False) as stream:
            content = stream.read(MAX_BYTES + 1)
        require(len(content) == version[2] and list(_file_version(fd)) == version, 409, STALE)
        return content


def _folder_version(fd):
    info = os.fstat(fd)
    return ["d", info.st_dev, info.st_ino]


def _item(project, device, path, *, folder=False, name=None):
    require(len(path.encode()) <= 2048, 400)
    row, rel = _root(project, path)
    with project_files.opened(row, rel, directory=folder) as fd:
        version = _folder_version(fd) if folder else _file_version(fd)
    return {"key": _handle(device, path, version, row), "folder": folder,
            "name": name or _UPLOAD_NAME.sub(r"\1", path.rsplit("/", 1)[-1]),
            "size": 0 if folder else version[2]}


def listing(project, device, data):
    require(data.keys() <= {"key", "offset"} and re.fullmatch(r"\d{1,6}", data.get("offset", "0")), 400)
    path = _check(project, device, data["key"], folder=True) if data.get("key") else ""
    start = int(data.get("offset", "0"))
    batch = 60
    choices = {}
    if path.startswith("@roots/"):
        row, rel = _root(project, path)
        for item in project_files.entries(row, rel):
            if _name_ok(item["name"]):
                choices[item["name"]] = (path + "/" + item["name"], item["type"] == "directory")
    else:
        if not path:
            for i, row in enumerate((project.inventory or {}).get("roots", ())):
                base = Path(row["path"]).name
                title = base if _name_ok(base) else "项目目录"
                choices[f"{title} · 项目 {i+1}"] = ("@roots/" + row["root_id"], True)
        rows, _, _ = collect_user_visible_workspace_files(project.directory,
                                                         server_workdir=ServerState.get_workdir(),
                                                         context=project.owner)
        prefix = path + "/" if path else ""
        for item in rows:
            if not item.relative_path.startswith(prefix):
                continue
            name, sep, _ = item.relative_path[len(prefix):].partition("/")
            if _name_ok(name):
                choices[name] = (prefix + name, bool(sep))
    items = []
    ordered = sorted(choices, key=lambda n: (not choices[n][1], n.casefold()))
    for name in ordered[start:start+batch]:
        full, folder = choices[name]
        try:
            label = name if folder else None
            if full == "upload" and folder:
                label = "上传的附件"
            items.append(_item(project, device, full, folder=folder, name=label))
        except (HTTPException, OSError):
            continue  # Missing, not a regular file, or a grant changed during enumeration.
    return {"items": items, "next": str(start+batch) if start+batch < len(ordered) else ""}


async def _project(gateway, device):
    require(device.agent, 403, "需要在电脑上授权使用智能体")
    selection = device.selection
    session = await gateway.reader.resolve(selection)
    owner = workdirs.WorkspaceContext(**gateway.reader.account, workspace_id=selection.workspace)
    project = await asyncio.to_thread(Project.get, owner)
    require(project.generation == selection.generation and project.directory == Path(session.workdir), 409, STALE)
    gateway.check_current(device)
    return project


def _upload_dest(device, receipt, name):
    require(_name_ok(name) and len(name.encode()) <= 210 and re.fullmatch(r"[0-9a-f]{32}", receipt),
            400, "请检查文件名或换一个文件")
    return _mac(device, ("upload:" + receipt).encode()).hex()[:12] + "--" + name


def _uploaded(project, device, data):
    # A network switch can lose the response after the file is installed.
    # Recover a handle only for the original bytes in the same conversation.
    require(set(data) == {"request", "name", "sha256"} and re.fullmatch("[a-f0-9]{64}", data["sha256"]), 400)
    dest = _upload_dest(device, data["request"], data["name"])
    item = _item(project, device, "upload/" + dest)
    blob = _check(project, device, item["key"], read=True)
    require(hmac.compare_digest(hashlib.sha256(blob).hexdigest(), data["sha256"]), 409, STALE)
    return item


def _references(project, device, paths, name):
    # A message can suggest a basename, never a local path. Limit the result
    # to the same filtered project inventory that feeds the mobile file sheet.
    rows, _, truncated = collect_user_visible_workspace_files(
        project.directory, server_workdir=ServerState.get_workdir(), context=project.owner)
    require(not name or not truncated, 409, "文件较多，请从电脑文件中选择")
    allowed = set()
    for row in rows:
        parts = row.relative_path.split("/")
        if not all(_name_ok(part) for part in parts):
            continue
        if (paths and row.relative_path in paths) or (name and _UPLOAD_NAME.sub(r"\1", parts[-1]) == name):
            allowed.add(row.relative_path)
    if name:
        require(len(allowed) <= 1, 409, "项目中有同名文件，请从电脑文件中选择")
    items = []
    for path in paths or sorted(allowed):
        if path not in allowed:
            continue
        try:
            items.append(_item(project, device, path))
        except (HTTPException, OSError):
            continue
    require(items, 404, "未找到可预览的文件，请从电脑文件中选择")
    return {"items": items, "missing": max(0, len(paths) - len(items))}


async def _resolve_files(gateway, device, project, data):
    from ...runtime.async_resume import _workspace_files
    from ..session_activity_jobs import Scope, activity_records
    from .tasks import source_version, verified
    from .workspace import _results

    paths = []
    if set(data) == {"name"}:
        require(_name_ok(data["name"]), 400)
    else:
        require(set(data) == {"task", "source"} and data["source"], 400)
        session = await gateway.reader.resolve(device.selection)
        _, jobs, pending = await asyncio.to_thread(activity_records, {session.id: Scope.of(session)})
        task = data["task"]
        event = _results(session).get(task)
        rows = jobs[session.id]
        require(task in rows and session.id not in pending and verified(session, event, rows)
                and not rows[task].get("sync_pending")
                and source_version(device, event) == data["source"], 409, "请重新打开原任务")
        paths = _workspace_files(event)
    gateway.check_current(device)
    return await asyncio.to_thread(_references, project, device, paths, data.get("name"))


async def browse(gateway, device, action, data):
    project = await _project(gateway, device)
    if action == "files":
        result = JSONResponse(await asyncio.to_thread(listing, project, device, data))
    elif action == "references":
        result = JSONResponse(await _resolve_files(gateway, device, project, data))
    elif action == "uploaded":
        result = JSONResponse(await asyncio.to_thread(_uploaded, project, device, data))
    else:
        require(set(data) == {"key"}, 400)
        blob = await asyncio.to_thread(_check, project, device, data["key"], read=True)
        result = Response(blob, media_type="application/octet-stream",
                          headers={"Content-Disposition": "attachment"})
    await asyncio.to_thread(project.validate)
    gateway.check_current(device)
    return result


def _install(project, device, dest, content):
    project.validate()
    row, _ = _root(project, "")
    with project_files.opened(row, "", directory=True) as root:
        try:
            os.mkdir("upload", mode=0o700, dir_fd=root)
        except FileExistsError:
            pass
    with project_files.opened(row, "upload", directory=True) as directory:
        tmp = ".phone-" + secrets.token_hex(16)
        fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as out:
                out.write(content)
                out.flush()
                os.fsync(out.fileno())
            project.validate()
            try:
                rename_exclusive(tmp, dest, src_dir_fd=directory, dst_dir_fd=directory)
            except FileExistsError:
                with project_files.opened(row, "upload/" + dest) as existing:
                    with os.fdopen(existing, "rb", closefd=False) as inp:
                        require(inp.read(MAX_BYTES+1) == content, 409, STALE)
        finally:
            try:
                os.unlink(tmp, dir_fd=directory)
            except FileNotFoundError:
                pass
    return _item(project, device, "upload/" + dest)


async def upload(gateway, request, cookie):
    gateway.ready()
    device = gateway.current(gateway.bindings.identify(cookie))
    gateway.throttle("upload:" + device.id, 16)
    headers = request.headers
    require(headers.getlist("content-type") == ["application/octet-stream"], 415)
    require(headers.getlist("x-tcode-focus") == [device.focus], 409, "会话已切换，请重新选择")
    name = unquote(headers.get("x-tcode-filename", ""), errors="strict")
    receipt = headers.get("x-tcode-upload", "")
    dest = _upload_dest(device, receipt, name)
    project = await _project(gateway, device)
    content = bytearray()
    async for chunk in request.stream():
        require(len(content) + len(chunk) <= MAX_BYTES, 413, "请选择 25 MB 以内的文件")
        content.extend(chunk)
    async with gateway.writes:
        await gateway.reader.resolve(device.selection)
        gateway.check_current(device)
        result = await asyncio.to_thread(_install, project, device, dest, content)
        gateway.check_current(device)
    return JSONResponse(result)


async def attachments(turn, raw):
    from .._shared import _message_input_images
    from ..message_resources import _build_message_resource_context
    keys = json.loads(raw)
    require(isinstance(keys, list) and 0 < len(keys) <= 6 and all(isinstance(k, str) for k in keys)
            and len(set(keys)) == len(keys), 400, "一次最多选择 6 个文件")
    device = turn.first.device
    project = await _project(turn.gateway, device)

    def stage():
        refs = [_check(project, device, key) for key in keys]
        require(sum(size for _, size in refs) <= MAX_BYTES * 2, 413, "附件合计超过 50 MB，请分次发送")
        context = _build_message_resource_context("", session_id=turn.sid, workdir=turn.session.workdir,
                                                  file_refs=[{"path": p} for p, _ in refs], owner=project.owner)
        images = _message_input_images(context, workdir=turn.session.workdir)
        project.validate()
        for key in keys:
            _check(project, device, key)
        labels = [json.dumps(_UPLOAD_NAME.sub(r"\1", Path(p).name), ensure_ascii=False) for p, _ in refs]
        return context, "\n\n附件：" + "、".join(labels), images

    try:
        result = await asyncio.to_thread(stage)
    except (ValueError, OSError) as exc:
        raise HTTPException(409, "附件未能读取，请检查文件后重新选择") from exc
    turn.gateway.check_current(device)
    return result
