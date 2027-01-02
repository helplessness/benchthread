"""Content-addressed research files with no-follow reads and no replacement of old bytes."""
from __future__ import annotations

import hashlib
import io
import os
import re
import uuid
from pathlib import Path

from fastapi import HTTPException

from .models import canonical_json, sha256_text
from .store import ResearchEventStore


def version_root(workdir, owner, project, *, settings=None):
    key = sha256_text(canonical_json([*owner, project])).removeprefix("sha256:")
    return ResearchEventStore.db_path(workdir, settings=settings).parent / "versions" / key


def _publish(root: Path, folder: Path, source, *, extension="", manifest=None):
    """Stream once into a private file. Publish the completed inode under its SHA-256."""
    from ..server import managed_files
    digest = hashlib.sha256()
    size = 0
    temp = ".version-" + uuid.uuid4().hex
    with managed_files.parent(root, folder / temp, create=True) as (directory, name):
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as output:
                while chunk := source.read(1024 * 1024):
                    if not size and manifest is not None:
                        # Record only an allow-listed schema while the owner is already
                        # archiving the file. Discovery must never reopen its rows.
                        from .question_inputs import prediction_format

                        manifest["prediction_format"] = prediction_format(chunk[:1024])
                    size += len(chunk)
                    digest.update(chunk)
                    output.write(chunk)
                output.flush()
                os.fsync(output.fileno())
            final = digest.hexdigest() + extension
            try:
                os.link(name, final, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
            except FileExistsError:
                with managed_files.opened(root, folder / final) as saved:
                    if hashlib.file_digest(saved, "sha256").digest() != digest.digest():
                        raise ValueError("存档文件内容已变化，已阻止覆盖，请核对原文件")
        finally:
            os.unlink(name, dir_fd=directory)
    return digest.hexdigest(), size


def table_archive(workdir, goal_id):
    return Path(workdir).resolve() / ".tcode" / "goal-tables" / sha256_text(goal_id).removeprefix("sha256:")[:24]


def save_table(workdir, goal_id, filename, data):
    """Publish a table from an explicit user import or manual entry."""
    root = Path(workdir).resolve()
    archive = table_archive(root, goal_id)
    folder = root / "upload" / "goal-data" / archive.name
    extension = ".tsv" if filename.lower().endswith(".tsv") else ".csv"
    # Keep a private immutable copy independent of the user-visible working file.
    _publish(root, archive, io.BytesIO(data))
    digest, _ = _publish(root, folder, io.BytesIO(data), extension=extension)
    return (folder / (digest + extension)).relative_to(root).as_posix()


def record_file(execution_root, path, *, archive=None):
    from ..server import managed_files
    root = Path(execution_root).resolve()
    candidate = root / path
    relative = candidate.relative_to(root)
    if not relative.parts or ".." in relative.parts:
        raise ValueError("产物路径超出实验目录")
    metadata = {}
    try:
        with managed_files.opened(root, candidate) as stream:
            if archive is not None:
                tabular = relative.suffix.lower() in {".csv", ".tsv"}
                digest, size = _publish(archive.parent.parent, archive, stream,
                                        manifest=metadata if tabular else None)
            else:
                size = os.fstat(stream.fileno()).st_size
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
    except (OSError, HTTPException) as exc:
        raise ValueError(f"无法核对文件 {relative}，请检查文件是否存在且未被替换为链接") from exc
    return {"relative_path": relative.as_posix(), "sha256": digest, "size": size,
            **({"archived": True} if archive is not None else {}), **metadata}


def check_input_versions(items, workdir, *, selected=False):
    """Local file references must match the pinned version. Never resolve portable IDs as paths."""
    checked = []
    visible = None
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("实验输入格式无效")
        path = item.get("relative_path")
        if not path:
            checked.append(item)
            continue
        if not isinstance(path, str) or Path(path).is_absolute() or ".." in Path(path).parts or not workdir:
            raise ValueError("实验输入必须使用工作区内相对路径")
        if any(part.startswith(".") for part in Path(path).parts):
            raise ValueError("不能把内部文件作为实验输入")
        if selected:
            # The picker and explicit API uploads have the same visibility boundary.
            # Trusted references inherited from frozen runs may live in other execution roots.
            if visible is None:
                from ..server.workspace_files import collect_user_visible_workspace_files
                root = Path(workdir).resolve()
                files, _, _ = collect_user_visible_workspace_files(root)
                visible = {file.path.relative_to(root).as_posix() for file in files}
            if path not in visible:
                raise ValueError(f"输入 {path} 不在可选的工作区文件中，请重新选择")
        expected = item.get("sha256")
        current = record_file(workdir, path)
        if expected is not None and expected != current["sha256"]:
            raise ValueError(f"输入 {path} 内容已变化，请恢复原版本或明确选择新的输入，未沿用旧记录")
        checked.append({**item, **current})
    return checked


def version_response(archive, artifact):
    """Serve only the stored snapshot for an owner-checked public workflow output."""
    from ..server import managed_files
    digest = artifact.get("sha256", "")
    if artifact.get("archived") is not True or not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise HTTPException(404, "本产物没有可用的冻结副本")
    response = managed_files.response(archive.parent.parent, archive / digest,
                                      filename=Path(artifact["relative_path"]).name,
                                      media_type="application/octet-stream")
    path = Path(response.path)
    try:
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise HTTPException(409, "冻结副本校验失败，已停止下载")
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return response
