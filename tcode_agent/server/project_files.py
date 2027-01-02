"""Descriptor-relative reads from a user-selected desktop project."""
import hashlib
import os
import secrets
import stat
from contextlib import ExitStack, contextmanager
from pathlib import Path

from fastapi import HTTPException

from ..atomic_storage import rename_exclusive
from . import desktop_grants, workdirs, project_roots

PREFIX = "@project"


def binding(runtime, context):
    return project_roots.find_root(runtime, context, "primary")


def project_names(runtime, context):
    if os.environ.get("TCODE_DESKTOP_MANAGED") != "1":
        return {}
    with project_roots.database(runtime) as db:
        db.execute("BEGIN")
        result = {}
        for row in db.execute(
            """SELECT r.workspace,r.generation,p.path,s.display_name FROM desktop_root_sets r JOIN workspace_states s
               ON (s.workspace_id,s.tenant_id,s.user_id,s.generation)=(r.workspace,r.tenant,r.user,r.generation)
               LEFT JOIN desktop_roots p ON (p.tenant,p.user,p.workspace,p.generation)=(r.tenant,r.user,r.workspace,r.generation)
               AND p.root_id='primary' WHERE r.tenant=? AND r.user=?""",
            (context.tenant_id, context.user_id)):
            key = (context.tenant_id, context.user_id, row["workspace"], row["generation"])
            desktop_grants.verify_mirror(runtime, db, key)
            result[row["workspace"]] = row["display_name"] or (
                Path(row["path"]).name if row["path"] else row["workspace"].rsplit("-", 1)[0])
        return result


@contextmanager
def opened(row, rel, directory=False, *, environment=False):
    desktop_grants.check(row)
    parts = rel.split("/") if rel else []
    if any(not p or p.startswith(".") or p == "node_modules" for p in parts) and not (
        environment and project_roots.environment_readable(rel)
    ):
        raise HTTPException(403, "项目路径不可访问")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with ExitStack() as stack:
        def op(name, mode, parent=None):
            fd = os.open(name, mode, dir_fd=parent)
            stack.callback(os.close, fd)
            return fd
        try:
            fd = op(row["path"], flags | os.O_DIRECTORY)
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) != (row["device"], row["inode"]):
                raise HTTPException(409, "项目目录已移动或替换")
            for i, part in enumerate(parts):
                fd = op(part, flags | (os.O_DIRECTORY if directory or i < len(parts)-1 else 0), fd)
        except OSError as exc:
            raise HTTPException(404, "项目文件不可用") from exc
        if not directory and (not stat.S_ISREG(os.fstat(fd).st_mode) or os.fstat(fd).st_nlink != 1):
            raise HTTPException(400, "请选择普通文件")
        desktop_grants.check(row)
        yield fd


def available(row):
    try:
        with opened(row, "", directory=True):
            return True
    except HTTPException:
        return False


def darwin_directory_path(info):
    """Address an open directory by its device and inode on macOS."""
    return Path(f"/.vol/{info.st_dev}/{info.st_ino}")


def snapshot(row, rel, workspace):
    # Publish the selected version under its digest for sandbox reads and remote uploads.
    cache = workspace / "project-inputs"
    with opened(row, rel) as fd, ExitStack() as stack:
        before = os.fstat(fd)
        limit = 100 * 1024 * 1024
        if before.st_size > limit:
            raise HTTPException(413, "输入文件超过 100 MiB")
        cache.mkdir(exist_ok=True)

        def op(path, flags, **kwargs):
            descriptor = os.open(path, flags | os.O_NOFOLLOW, **kwargs)
            stack.callback(os.close, descriptor)
            return descriptor

        parent = op(cache, os.O_DIRECTORY)
        name = Path(rel).name
        temporary = ".tmp-" + secrets.token_hex(12)
        out = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        try:
            digest = hashlib.sha256()
            size = 0
            with os.fdopen(out, "wb") as output:
                while chunk := os.read(fd, 1024 * 1024):
                    size += len(chunk)
                    if size > limit:
                        raise HTTPException(413, "输入文件超过 100 MiB")
                    digest.update(chunk)
                    output.write(chunk)
            if before.st_mtime_ns != os.fstat(fd).st_mtime_ns or before.st_size != size:
                raise HTTPException(409, "文件在读取期间发生变化，请重试")
            digest_name = digest.hexdigest()
            try:
                os.mkdir(digest_name, 0o700, dir_fd=parent)
            except FileExistsError:
                pass
            dest = op(digest_name, os.O_DIRECTORY, dir_fd=parent)
            os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=dest)
        finally:
            try:
                os.unlink(temporary, dir_fd=parent)
            except FileNotFoundError:
                pass
    return cache / digest_name / name


def managed_input_snapshot(workspace, relative):
    info = workspace.stat()
    return snapshot({"path": workspace, "device": info.st_dev, "inode": info.st_ino}, relative, workspace)


def _tool_workspace(extra):
    if os.environ.get("TCODE_DESKTOP_MANAGED") != "1":
        return None
    runtime = os.environ.get("TCODE_WORKDIR", "")
    workspace = extra.get("workdir")
    if not runtime or not workspace:
        return None
    owner = workdirs.workspace_context_from_managed_path(runtime, workspace)
    if not owner or any(extra.get(key) != getattr(owner, key) for key in ("workspace_id", "tenant_id", "user_id")):
        return None
    expected = workdirs.resolve_user_workdir_path(runtime, owner.workspace_id, tenant_id=owner.tenant_id, user_id=owner.user_id)
    if Path(workspace).resolve() != expected:
        return None
    return runtime, owner


def tool_owner(extra):
    if workspace := _tool_workspace(extra):
        runtime, owner = workspace
        workdirs.assert_workspace_active(runtime, owner)
        return owner
    return None


def tool_inventory(extra):
    if workspace := _tool_workspace(extra):
        return project_roots.inventory(*workspace)
    return None


def _tool_root(extra, root_id):
    if workspace := _tool_workspace(extra):
        return project_roots.find_root(*workspace, root_id, require_active=True)
    return None


def selected_tool_grant(decision, extra):
    """Never reinterpret a resolved file as belonging to the current default."""
    root_id = decision.metadata.get("desktop_root_id")
    if not root_id:
        return None
    if isinstance(root_id, str):
        row = _tool_root(extra, root_id)
        if row and row["grant_id"] == decision.metadata.get("desktop_grant_id"):
            return row
    raise HTTPException(409, "项目目录授权已变更，请重新选择")


def publish_bound(runtime, owner, row, relative, data, *, expected=None, source_sha256=None, hash_source=False):
    """Publish only while the same workspace generation still owns this directory."""
    return _publish_authorized(
        runtime, owner, row, relative, data, expected=expected, source_sha256=source_sha256, hash_source=hash_source,
    )


def _publish_authorized(runtime, owner, grant, relative, data, *, expected, optional=False, source_sha256=None, hash_source=False):
    from ..runtime.sandbox.macos_native import publish_file

    with publication_guard(runtime, owner, grant, optional=optional) as before_publish:
        if before_publish is not None:
            with opened(grant, "", directory=True) as fd:
                return publish_file(
                    fd, relative, data, expected=expected, before_publish=before_publish, source_sha256=source_sha256,
                    hash_source=hash_source,
                )


@contextmanager
def publication_guard(runtime, owner, grant, *, optional=False):
    """Check a bound grant and yield the final authorization check to call after staging."""
    if os.environ.get("TCODE_DESKTOP_MANAGED") != "1":
        if optional:
            yield None
            return
        raise HTTPException(409, "项目关联或写入权限已变更")
    with project_roots.database(runtime) as db:
        with db:
            db.execute("BEGIN")
            current = project_roots._read_root(runtime, db, owner, grant["root_id"], require_active=not optional)
        if not _same_writable_grant(current, grant):
            if optional:
                yield None
                return
            raise HTTPException(409, "项目关联或写入权限已变更")

        def before_publish():
            # Keep the write lock through the final filesystem operation, after the bytes are staged.
            db.execute("BEGIN IMMEDIATE")
            current = project_roots._read_root(runtime, db, owner, grant["root_id"], require_active=not optional)
            if not _same_writable_grant(current, grant):
                raise HTTPException(409, "项目关联或写入权限已变更")

        yield before_publish


def _same_writable_grant(current, grant):
    return current is not None and current["access"] == "rw" and current == dict(grant)


def mirror_upload(runtime, owner, grant, relative, temporary):
    """A change to the optional project copy must not redirect or discard the chat attachment."""
    if grant["root_id"] == "primary" and grant["access"] == "rw":
        with temporary.open("rb") as source:
            _publish_authorized(runtime, owner, grant, relative, source, expected=None, optional=True)


def rename_bound(runtime, owner, grant, relative, name):
    if any(not part or part.startswith(".") for part in relative.split("/")):
        raise HTTPException(403, "项目路径不可访问")
    parent, _, old = relative.rpartition("/")
    with publication_guard(runtime, owner, grant) as before_publish:
        before_publish()
        with opened(grant, parent, directory=True) as fd:
            if not stat.S_ISREG(os.stat(old, dir_fd=fd, follow_symlinks=False).st_mode):
                raise HTTPException(400, "只能操作普通项目文件")
            try:
                rename_exclusive(old, name, src_dir_fd=fd, dst_dir_fd=fd)
            except FileExistsError as exc:
                raise HTTPException(409, "目标名称已存在") from exc


def iter_entries(row, rel, needle=""):
    with opened(row, rel, directory=True) as fd, os.scandir(fd) as scan:
        for item in scan:
            if needle and not item.name.casefold().startswith(needle):
                continue
            if item.name.startswith(".") or item.name == "node_modules" or item.is_symlink():
                continue
            if not (item.is_file(follow_symlinks=False) or item.is_dir(follow_symlinks=False)):
                continue
            try:
                size = item.stat(follow_symlinks=False).st_size if item.is_file(follow_symlinks=False) else 0
            except FileNotFoundError:
                continue  # An experiment may replace or remove an output during enumeration.
            yield {"name": item.name, "path": "/".join(filter(None, (rel, item.name))), "size": size,
                   "type": "directory" if item.is_dir(follow_symlinks=False) else "file"}


def entries(row, rel):
    return sorted(iter_entries(row, rel), key=lambda item: (item["type"] != "directory", item["name"].casefold()))


def trash_bound(runtime, scope, grant, rel, *, expected=None):
    """Use the macOS Trash (including Put Back); never fall back to unlink."""
    import subprocess
    import sys
    if sys.platform != "darwin" or any(not p or p.startswith(".") or p == "node_modules" for p in rel.split("/")):
        raise HTTPException(400, "只能将已关联项目内的普通文件或文件夹移到废纸篓")
    parent, _, name = rel.rpartition("/")
    with publication_guard(runtime, scope, grant) as before_publish:
        before_publish()
        with opened(grant, parent, directory=True) as src:
            mode = os.stat(name, dir_fd=src, follow_symlinks=False).st_mode
            if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
                raise HTTPException(400, "不支持移动符号链接或特殊文件")
            if expected is not None:
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                with os.fdopen(os.open(name, flags, dir_fd=src), "rb") as current:
                    info = os.fstat(current.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or current.read(len(expected) + 1) != expected:
                        raise HTTPException(409, "文件已变化，未执行撤销")
            try:
                subprocess.run(["/usr/bin/trash", "./" + name], cwd=darwin_directory_path(os.fstat(src)),
                               stdin=subprocess.DEVNULL, capture_output=True,
                               check=True, timeout=15)
            except (OSError, subprocess.SubprocessError) as exc:
                raise HTTPException(409, "系统未确认移入废纸篓，请检查原位置；不会永久删除") from exc


def search(row, query, limit, scan_limit=4000):
    pending, hits, scanned = [""], [], 0
    words = query.casefold().split()
    while pending:
        for item in entries(row, pending.pop()):
            scanned += 1
            if scanned > scan_limit:
                return hits, scanned, True
            if item["type"] == "directory":
                pending.append(item["path"])
            elif all(word in item["path"].casefold() for word in words):
                hits.append({**item, "origin": "project"})
                if len(hits) >= limit:
                    return hits, scanned, True
    return hits, scanned, False
