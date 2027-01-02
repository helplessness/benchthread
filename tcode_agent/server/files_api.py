"""Workspace file browsing, safe downloads and immutable attachment uploads.

Routes own HTTP validation; ownership and workspace resolution come from _shared.
This module never imports the application entry point.
"""

import asyncio
import errno
import hashlib
import heapq
import logging
import mimetypes
import os
import re
import uuid
import tempfile
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field
from python_multipart.exceptions import MultipartParseError
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile as MultipartUploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from .server_discovery import configured
from .. import desktop_scope
from . import project_files, project_roots, managed_files

from ._shared import (
    ServerState,
    SessionManager,
    workdir_utils,
)
from .session_transfers import excerpt_sessions
from .workspace_scope import (
    _resolve_user_workdir_path,
    _session_owner_kwargs,
    _workdir_name_from_path,
    _workspace_context_from_request,
)
from ..presentation import find_presented_image_block, inspect_image_file
from .workspace_files import collect_user_visible_workspace_files

router = APIRouter()
_logger = logging.getLogger(__name__)
_DEFAULT_UPLOAD_BYTES = 100 * 1024 * 1024
_MULTIPART_OVERHEAD_BYTES = 64 * 1024


@router.get("/api/files/history")
async def asset_history(
    request: Request,
    workspace_id: str = Query(default=""),
    run_id: str = Query(default=""),
    path: str = Query(default=""),
    change_q: Annotated[str, Query()] = "",
    change_status: Annotated[str, Query()] = "",
    change_offset: Annotated[int, Query(ge=0)] = 0,
    change_limit: Annotated[int, Query(ge=1, le=200)] = 100,
):
    from ..runtime.asset_history import history
    context = _workspace_context_from_request(request, workspace_id=workspace_id)
    workdir_utils.assert_workspace_active(ServerState.get_workdir(), context)
    root, _ = _resolve_workspace_file_path("", context)
    try:
        return await asyncio.to_thread(
            history, root, run_id, path,
            change_query=change_q, change_status=change_status,
            change_offset=change_offset, change_limit=change_limit,
        )
    except ValueError as error:
        raise HTTPException(404, str(error)) from error


@router.get("/api/files/history/runs")
async def asset_history_runs(
    request: Request,
    workspace_id: str = Query(default=""),
    q: Annotated[str, Query()] = "",
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    started_from: Annotated[float | None, Query()] = None,
    started_before: Annotated[float | None, Query()] = None,
):
    from ..runtime.asset_history import list_runs
    context = _workspace_context_from_request(request, workspace_id=workspace_id)
    workdir_utils.assert_workspace_active(ServerState.get_workdir(), context)
    root, _ = _resolve_workspace_file_path("", context)
    return await asyncio.to_thread(list_runs, root, q, offset, limit, started_from, started_before)


_UNSAFE_INLINE_SUFFIXES = {".html", ".htm", ".svg"}
_UNSAFE_INLINE_MEDIA_TYPES = {"text/html", "application/xhtml+xml", "image/svg+xml"}
def _site_path(base, relative):
    """Scope system state out of user files before resolution and descriptor-based I/O."""
    path = Path(relative)
    if (path.is_absolute() or "\\" in relative or "\x00" in relative
            or any(part.startswith(".") for part in path.parts)):
        raise HTTPException(403, "文件不可用")
    try:
        return desktop_scope.checked(base / path)
    except (ValueError, OSError, RuntimeError) as exc:
        raise HTTPException(403, "文件不可用") from exc


def _site_workspace(base, context):
    try:
        owner = desktop_scope.scope(base)
        if (owner["tenant_id"], owner["user_id"], owner["workspace_id"]) != (
                context.tenant_id, context.user_id, context.workspace_id):
            raise ValueError
    except (ValueError, OSError) as exc:
        raise HTTPException(403, "工作区不可用") from exc


def _resolve_workspace_file_path(
    path: str,
    context: workdir_utils.WorkspaceContext,
    *,
    desktop_preview: bool = False,
) -> tuple[Path, Path]:
    base_path = _resolve_user_workdir_path(
        context.workspace_id,
        context,
    ).resolve(strict=False)
    raw_path = str(path or "").strip()
    if configured():
        _site_workspace(base_path, context)
        return base_path, _site_path(base_path, raw_path)
    if desktop_preview and os.environ.get("TCODE_DESKTOP_MANAGED") == "1" and raw_path.startswith(("/workspace/project-inputs/", "/workspace/artifacts/jobs/", "/workspace/artifacts/local/")):
        # Unlinked desktop workspaces have no root inventory to translate managed links.
        raw_path = project_roots.managed_input_relative(raw_path, base_path) or raw_path
    try:
        full_path = (base_path / raw_path).resolve(strict=False) if raw_path else base_path
        full_path.relative_to(base_path)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(403, "Access denied")
    return base_path, full_path


def _require_visible_workspace_file(
    path: str,
    context: workdir_utils.WorkspaceContext,
) -> tuple[Path, Path]:
    base_path, full_path = _resolve_workspace_file_path(path, context)
    if not full_path.is_file() or full_path.is_symlink():
        raise HTTPException(404, "File not found")
    visible, _scanned, _truncated = collect_user_visible_workspace_files(
        base_path,
        server_workdir=ServerState.get_workdir(),
        context=context,
    )
    resolved = full_path.resolve(strict=False)
    if not any(item.path.resolve(strict=False) == resolved for item in visible):
        raise HTTPException(403, "File is not user-visible")
    return base_path, full_path


def _is_unsafe_inline_file(filename: str, media_type: str) -> bool:
    suffix = Path(str(filename or "")).suffix.lower()
    content_type = str(media_type or "").split(";", 1)[0].strip().lower()
    return suffix in _UNSAFE_INLINE_SUFFIXES or content_type in _UNSAFE_INLINE_MEDIA_TYPES


def _search_workspace_files(
    base_dir: Path,
    *,
    query: str = "",
    limit: int = 40,
    server_workdir: str = "",
    workspace_context: workdir_utils.WorkspaceContext | None = None,
) -> tuple[list[dict[str, Any]], int, bool]:
    """Search the uploaded/generated file allowlist for one workspace."""

    workspace_root = base_dir.resolve(strict=False)
    normalized_query = str(query or "").strip().casefold()[:200]
    query_tokens = [part for part in re.split(r"\s+", normalized_query) if part]
    bounded_limit = max(1, min(100, int(limit or 40)))
    candidates: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    visible_files, scanned, truncated = collect_user_visible_workspace_files(
        workspace_root,
        server_workdir=server_workdir,
        context=workspace_context,
    )
    for candidate in visible_files:
        path = candidate.path
        relative = candidate.relative_path
        if configured():
            try:
                _site_path(workspace_root, relative)
            except HTTPException:
                continue
        name = path.name
        try:
            stat = path.stat()
        except OSError:
            continue

        searchable_path = relative.casefold()
        searchable_name = name.casefold()
        if query_tokens and not all(token in searchable_path for token in query_tokens):
            continue

        if not normalized_query:
            score: tuple[Any, ...] = (
                0,
                -float(stat.st_mtime),
                relative.count("/"),
                searchable_path,
            )
        else:
            path_segments = searchable_path.split("/")
            if searchable_name == normalized_query or searchable_path == normalized_query:
                rank = 0
            elif searchable_name.startswith(normalized_query):
                rank = 1
            elif any(segment.startswith(normalized_query) for segment in path_segments):
                rank = 2
            elif normalized_query in searchable_name:
                rank = 3
            else:
                rank = 4
            score = (rank, relative.count("/"), searchable_path)

        candidates.append(
            (
                score,
                {
                    "name": name,
                    "path": relative,
                    "type": "file",
                    "size": int(stat.st_size),
                    "modified_at": float(stat.st_mtime),
                    "origin": candidate.origin,
                },
            )
        )

    candidates.sort(key=lambda item: item[0])
    return [item for _score, item in candidates[:bounded_limit]], scanned, truncated


def _directory_page(items, offset, limit):
    def order(item):
        return item["type"] != "directory", item["name"].casefold(), item["name"], item["path"]

    if limit is None:  # Keep older callers that request the full list working.
        return {"items": sorted(items, key=order)[offset:]}
    end = offset + limit
    # Directory enumeration is unordered. Keep the first end + 1 candidates, not the whole directory.
    rows = heapq.nsmallest(end + 1, items, key=order)
    return {"items": rows[offset:end], "next_offset": end if len(rows) > end else None}


@router.get("/api/files")
async def list_files(
    request: Request,
    path: str = Query(default=""),
    workspace_id: str = Query(default=""),
    offset: Annotated[int, Query(ge=0, le=2**31-1)] = 0,
    limit: Annotated[int | None, Query(ge=1, le=100)] = None,
    name_prefix: Annotated[str, Query(max_length=255)] = "",
):
    workspace_context = _workspace_context_from_request(request, workspace_id=workspace_id)
    needle = name_prefix.casefold()
    project = project_roots.inventory(ServerState.get_workdir(), workspace_context)
    if project_roots.uses_project_root(project, path):
        from collections import Counter
        names = Counter(Path(r["path"]).name for r in project["roots"])
        labels = {r["root_id"]: (r["path"] if names[Path(r["path"]).name] > 1 else Path(r["path"]).name)
                  for r in project["roots"]}
        if path in ("", "@roots") and (project["default_id"] != "primary" or len(project["roots"]) > 1 or path == "@roots"):
            roots = [
                {"name": labels[r["root_id"]], "path": "@roots/" + r["root_id"], "type": "directory",
                 "access": r["access"]} for r in project["roots"] if labels[r["root_id"]].casefold().startswith(needle)]
            page = _directory_page(roots, offset, limit) if limit or name_prefix or offset else {"items": roots}
            return {"path": path, "project_bound": True, "root_labels": labels, **page}
        row, relative = project_roots.resolve(project, path)
        page = await asyncio.to_thread(_directory_page, project_files.iter_entries(row, relative, needle), offset, limit)
        for item in page["items"]:
            item["path"] = "@roots/" + row["root_id"] + "/" + item["path"]
        return {"path": path, "project_bound": True, "root_labels": labels, **page}
    base_dir, full_path = _resolve_workspace_file_path(path, workspace_context)
    if not full_path.is_dir():
        raise HTTPException(400, "Not a directory")
    page = await asyncio.to_thread(_directory_page, _workspace_entries(base_dir, full_path, needle), offset, limit)
    return {"path": path, **page, "project_bound": False}


def _workspace_entries(base_dir, full_path, needle):
    scoped = configured()
    for entry in os.scandir(full_path):
        # Skip nonmatches before path resolution or a filesystem stat.
        if needle and not entry.name.casefold().startswith(needle):
            continue
        if entry.name.startswith(".") and entry.name not in [
            ".claude",
            ".tcode",
            ".agents",
        ]:
            continue
        if entry.name in ["__pycache__", "node_modules", ".git", "venv", ".venv"]:
            continue
        rel_path = os.path.relpath(entry.path, base_dir.as_posix())
        if scoped:
            try:
                _site_path(base_dir, rel_path)
            except HTTPException:
                continue
        item = {
            "name": entry.name,
            "path": rel_path,
            "type": "directory" if entry.is_dir() else "file",
        }
        if not entry.is_dir():
            try:
                item["size"] = entry.stat().st_size
            except:
                item["size"] = 0
        yield item


@router.get("/api/files/search")
async def search_files(
    request: Request,
    q: str = Query(default=""),
    workspace_id: str = Query(default=""),
    limit: int = Query(default=40, ge=1, le=100),
):
    workspace_context = _workspace_context_from_request(request, workspace_id=workspace_id)
    workdir_utils.assert_workspace_active(ServerState.get_workdir(), workspace_context)
    base_dir, _full_path = _resolve_workspace_file_path("", workspace_context)
    project = project_roots.inventory(ServerState.get_workdir(), workspace_context)
    unavailable = []
    if project and project["roots"]:
        items, scanned, truncated = [], 0, False
        for row in project["roots"]:
            if len(items) >= limit or scanned >= 4000:
                truncated = True
                break
            name = Path(row["path"]).name
            label = row["path"] if sum(Path(r["path"]).name == name for r in project["roots"]) > 1 else name
            try:
                hits, count, more = await asyncio.to_thread(project_files.search, row, q, limit-len(items), 4000-scanned)
            except (HTTPException, OSError) as exc:
                if isinstance(exc, HTTPException) and exc.status_code not in (404, 409):
                    raise
                unavailable.append(label)
                continue
            for hit in hits:
                hit["display_path"] = label + "/" + hit["path"]
                hit["path"] = "@roots/" + row["root_id"] + "/" + hit["path"]
                hit["root_name"] = label
            items.extend(hits)
            scanned += count
            truncated |= more
    else:
        items, scanned, truncated = await asyncio.to_thread(
            _search_workspace_files, base_dir, query=q, limit=limit,
            server_workdir=ServerState.get_workdir(), workspace_context=workspace_context,
        )
    return {
        "workspace_id": workspace_context.workspace_id,
        "query": str(q or "").strip()[:200],
        **({"unavailable_roots": unavailable} if project and project["roots"] else {}),
        "items": items,
        "scanned": scanned,
        "truncated": truncated,
    }


@router.patch("/api/files/entry")
async def rename_workspace_file(payload: dict[str, Any], request: Request):
    workspace_id = str(payload.get("workspace_id") or "")
    context = _workspace_context_from_request(request, workspace_id=workspace_id)
    name = str(payload.get("name") or "").strip()
    if not name or name != Path(name).name or name.startswith(".") or len(name) > 255:
        raise HTTPException(400, "Invalid file name")
    path = str(payload.get("path") or "")
    runtime = ServerState.get_workdir()
    project = project_roots.inventory(runtime, context)
    try:
        if project and (project["roots"] or project_roots.explicit_reference(path)):
            row, rel = project_roots.resolve(project, path, write=True)
            await asyncio.to_thread(project_files.rename_bound, runtime, context, row, rel, name)
            return {"path": str(Path(path).with_name(name)), "name": name}
        base, source = await asyncio.to_thread(_require_visible_workspace_file, path, context)
        await asyncio.to_thread(managed_files.change, base, source, name)
        return {"path": source.with_name(name).relative_to(base).as_posix(), "name": name}
    except OSError as exc:
        if exc.errno == errno.ENOTSUP:
            raise HTTPException(409, "当前文件系统不支持安全重命名") from exc
        raise


@router.delete("/api/files/entry")
async def delete_workspace_file(
    request: Request,
    path: str = Query(...),
    workspace_id: str = Query(default=""),
):
    context = _workspace_context_from_request(request, workspace_id=workspace_id)
    runtime = ServerState.get_workdir()
    project = project_roots.inventory(runtime, context)
    if project and (project["roots"] or project_roots.explicit_reference(path)):
        row, rel = project_roots.resolve(project, path, write=True)
        await asyncio.to_thread(project_files.trash_bound, runtime, context, row, rel)
        return {"deleted": True, "trashed": True, "path": path}
    _base_path, target = await asyncio.to_thread(_require_visible_workspace_file, path, context)
    await asyncio.to_thread(managed_files.change, _base_path, target)
    return {"deleted": True, "path": path}


async def _preview_access(path: str, context, side_session_id: str) -> tuple[Path, Path]:
    if side_session_id:
        from .side_chat_context import side_chat_directory

        root = await side_chat_directory(context, side_session_id)
        if root != _resolve_user_workdir_path(context.workspace_id, context).resolve():
            # All reads below use managed_files' descriptor-relative no-follow
            # open. Never fall back to a same-named file in the parent project.
            target = root / path.strip().removeprefix("/workspace/")
            if not target.is_relative_to(root) or any(
                part.startswith(".") for part in target.relative_to(root).parts
            ):
                raise HTTPException(403, "Access denied")
            return root, target
    return await asyncio.to_thread(_resolve_local_file_access, path, context)


@router.get("/api/files/content")
async def get_file_content(
    request: Request,
    path: str = Query(...),
    workspace_id: str = Query(default=""),
    side_session_id: str = "",
):
    workspace_context = _workspace_context_from_request(request, workspace_id=workspace_id)
    _base_dir, full_path = await _preview_access(path, workspace_context, side_session_id)
    if not full_path.is_file():
        raise HTTPException(404, "File not found")
    try:
        content, size, truncated = await asyncio.to_thread(managed_files.read_text_preview, _base_dir, full_path)
        # Only a complete UTF-8 snapshot can identify a particular file version.
        digest = None if truncated else hashlib.sha256(content.encode("utf-8")).hexdigest()
        result = {"path": path, "content": content, "size": size, "truncated": truncated}
        if digest:
            result["sha256"] = digest
        return result
    except UnicodeDecodeError:
        raise HTTPException(400, "Cannot read file")


def _resolve_local_file_access(
    path: str,
    context: workdir_utils.WorkspaceContext,
) -> tuple[Path, Path]:
    runtime = ServerState.get_workdir()
    project = project_roots.inventory(runtime, context)
    if project:
        root = _resolve_user_workdir_path(context.workspace_id, context)
        relative = project_roots.managed_input_relative(path, root)
        if relative is not None:
            return root, project_files.managed_input_snapshot(root, relative)
        if project_roots.uses_project_root(project, path):
            row, rel = project_roots.resolve(project, path)
            return root, project_files.snapshot(row, rel, root)
    return _resolve_workspace_file_path(path, context, desktop_preview=True)


class FileExcerptRequest(BaseModel):
    """Offsets count Unicode code points in the LF-normalized preview."""

    model_config = ConfigDict(extra="forbid", strict=True)
    workspace_id: str = Field(min_length=1, max_length=128)
    source_session_id: str = Field(min_length=1, max_length=256)
    path: str = Field(min_length=1, max_length=2048)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    start: int = Field(ge=0, le=managed_files.TEXT_PREVIEW_BYTES)
    end: int = Field(gt=0, le=managed_files.TEXT_PREVIEW_BYTES)


def _read_selected_excerpt(payload: FileExcerptRequest, context, source, target):
    """Never accept excerpt text, a host root or a file grant from the caller."""
    runtime = ServerState.get_workdir()
    workdir_utils.assert_workspace_active(runtime, context)
    root = _resolve_user_workdir_path(context.workspace_id, context).resolve(strict=True)
    for session in (source, target):
        if not session.workdir or Path(session.workdir).resolve(strict=True) != root:
            raise HTTPException(409, "会话工作目录已变化，请重新选择")

    raw = payload.path
    if raw != raw.strip() or any(c in raw for c in ("\n", "\r", "\0")) or ".." in Path(raw).parts:
        raise HTTPException(400, "文件路径无效")
    project = project_roots.inventory(runtime, context)
    if project and project_roots.uses_project_root(project, raw) and not project_roots.managed_input_relative(raw, root):
        # Resolve the current desktop grant again. No implicit fallback to a
        # workspace file with the same name after a grant is revoked.
        row, relative = project_roots.resolve(project, raw)
        file = project_files.snapshot(row, relative, root)
        display = relative
    else:
        if project_roots.explicit_reference(raw):
            raise HTTPException(403, "项目文件已不可访问")
        relative = project_roots.managed_input_relative(raw, root) or raw
        _, file = _require_visible_workspace_file(relative, context)
        display = file.relative_to(root).as_posix()
    content, _, truncated = managed_files.read_text_preview(root, file)
    if truncated or hashlib.sha256(content.encode("utf-8")).hexdigest() != payload.sha256:
        raise HTTPException(409, "文件版本已变化，请重新打开文件并选择片段")
    content = content.replace("\r\n", "\n").replace("\r", "\n")
    start, end = payload.start, payload.end
    if end > len(content) or not content[start:end].strip():
        raise HTTPException(422, "请重新选择有效的文件片段")
    return {
        "display_path": display, "sha256": payload.sha256, "text": content[start:end],
        "start_line": content.count("\n", 0, start) + 1,
        "end_line": content.count("\n", 0, end - 1) + 1,
    }


@router.post("/api/sessions/{session_id}/file-excerpt")
async def resolve_file_excerpt(session_id: str, payload: FileExcerptRequest, request: Request):
    """Read-only verification for draft insertion and the final submit action."""
    if not 0 < payload.end - payload.start <= 4000:
        raise HTTPException(422, "请选择另一条会话和 1 至 4000 个字符")
    context = _workspace_context_from_request(request, workspace_id=payload.workspace_id)
    if context.workspace_id != payload.workspace_id:
        raise HTTPException(404, "工作区不可用")
    source, target = await excerpt_sessions(context, payload.source_session_id, session_id)
    try:
        return await asyncio.to_thread(_read_selected_excerpt, payload, context, source, target)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise HTTPException(409, "文件无法读取，请重新选择") from exc


@router.get("/api/files/download")
async def download_file(
    request: Request,
    path: str = Query(...),
    workspace_id: str = Query(default=""),
    side_session_id: str = "",
):
    workspace_context = _workspace_context_from_request(request, workspace_id=workspace_id)
    _base_dir, full_path = await _preview_access(path, workspace_context, side_session_id)

    if not full_path.is_file():
        raise HTTPException(404, "File not found")

    filename = full_path.name
    return await run_in_threadpool(
        managed_files.response, _base_dir, full_path,
        filename=filename,
        media_type="application/octet-stream",
    )


@router.get("/api/files/inline")
async def inline_file(
    request: Request,
    path: str = Query(...),
    workspace_id: str = Query(default=""),
    side_session_id: str = "",
):
    workspace_context = _workspace_context_from_request(request, workspace_id=workspace_id)
    _base_dir, full_path = await _preview_access(path, workspace_context, side_session_id)
    if not full_path.is_file():
        raise HTTPException(404, "File not found")

    filename = full_path.name
    media_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    if (_is_unsafe_inline_file(filename, media_type) or
            configured() and media_type not in {"image/png", "image/jpeg", "image/webp", "image/gif", "application/pdf"}):
        return await run_in_threadpool(
            managed_files.response, _base_dir, full_path,
            filename=filename,
            media_type="application/octet-stream",
        )
    return await run_in_threadpool(
        managed_files.response, _base_dir, full_path,
        filename=filename,
        media_type=media_type,
        content_disposition_type="inline",
    )


@router.get("/api/files/html-preview")
async def html_preview(
    request: Request,
    path: str = Query(...),
    workspace_id: str = Query(default=""),
    side_session_id: str = "",
):
    """Render workspace HTML in an opaque, offline iframe origin."""
    workspace_context = _workspace_context_from_request(request, workspace_id=workspace_id)
    _base_dir, full_path = await _preview_access(path, workspace_context, side_session_id)
    if not full_path.is_file() or full_path.suffix.lower() not in {".html", ".htm"}:
        raise HTTPException(404, "HTML file not found")
    return await run_in_threadpool(
        managed_files.response, _base_dir, full_path,
        media_type="text/html; charset=utf-8",
        content_disposition_type="inline",
        headers={
            "Content-Security-Policy": "sandbox allow-scripts; default-src 'none'; img-src data: blob:; style-src 'unsafe-inline'; script-src 'unsafe-inline'; font-src data:",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        },
    )


@router.get("/api/media/{asset_id}")
async def presented_image(
    request: Request,
    asset_id: str,
    session_id: str = Query(...),
):
    """Serve only images explicitly registered on a persisted assistant message."""

    workspace_context = _workspace_context_from_request(request)
    session = await SessionManager.get(
        str(session_id or "").strip(),
        **_session_owner_kwargs(workspace_context),
    )
    if session is None:
        raise HTTPException(404, "Session not found")

    block = find_presented_image_block(
        getattr(session, "messages", []) or [],
        asset_id,
    )
    if block is None or str(block.get("session_id") or "") != str(session.id):
        raise HTTPException(404, "Registered image not found")

    session_context = _workspace_context_from_request(
        request,
        workspace_id=str(getattr(session, "workspace_id", "") or ""),
    )
    _base_dir, full_path = _resolve_workspace_file_path(
        str(block.get("path") or ""),
        session_context,
    )
    private_copy = managed_files.snapshot(_base_dir, full_path)
    try:
        try:
            inspected = inspect_image_file(private_copy)
        except ValueError as exc:
            raise HTTPException(404, str(exc))

        expected_mime = str(block.get("mime_type") or "").strip().lower()
        detected_mime = str(inspected.get("mime_type") or "").strip().lower()
        if not expected_mime or expected_mime != detected_mime:
            raise HTTPException(409, "Registered image type changed")
        expected_size = int(block.get("size") or 0)
        if expected_size and expected_size != int(inspected.get("size") or 0):
            raise HTTPException(409, "Registered image content changed")
        expected_sha256 = str(block.get("sha256") or "").strip().lower()
        if expected_sha256 and expected_sha256 != str(inspected.get("sha256") or ""):
            raise HTTPException(409, "Registered image content changed")

        response = managed_files.SnapshotResponse(
            path=private_copy.as_posix(),
            background=BackgroundTask(private_copy.unlink, missing_ok=True),
            media_type=detected_mime,
        )
        response.headers["Content-Disposition"] = "inline"
        response.headers["Cache-Control"] = "private, no-cache"
        return response
    except BaseException:
        private_copy.unlink(missing_ok=True)
        raise


def _upload_limit() -> int:
    try:
        return max(1, int(os.environ.get("TCODE_UPLOAD_MAX_FILE_SIZE_BYTES") or _DEFAULT_UPLOAD_BYTES))
    except ValueError:
        return _DEFAULT_UPLOAD_BYTES


def _upload_too_large(limit: int) -> HTTPException:
    return HTTPException(413, f"单文件不能超过 {limit / (1024 * 1024):g} MiB（{limit} 字节）")


class _UploadBodyTooLarge(MultiPartException):
    pass


async def _workspace_upload(request: Request):
    limit = _upload_limit()
    body_limit = limit + _MULTIPART_OVERHEAD_BYTES
    content_length = request.headers.get("content-length", "")
    if content_length.isdecimal() and int(content_length) > body_limit:
        raise _upload_too_large(limit)
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "multipart/form-data":
        raise HTTPException(422, "缺少上传文件")

    async def bounded_body():
        received = 0
        async for chunk in request.stream():
            received += len(chunk)
            if received > body_limit:
                # MultiPartException also closes partially spooled files on older Starlette versions.
                raise _UploadBodyTooLarge("Upload body exceeds size limit")
            yield chunk

    try:
        form = await MultiPartParser(request.headers, bounded_body(), max_files=1).parse()
    except _UploadBodyTooLarge as exc:
        raise _upload_too_large(limit) from exc
    except (MultiPartException, MultipartParseError) as exc:
        raise HTTPException(400, "上传表单格式无效") from exc
    try:
        file = form.get("file")
        if not isinstance(file, MultipartUploadFile):
            raise HTTPException(422, "缺少上传文件")
        if file.size is not None and file.size > limit:
            raise _upload_too_large(limit)
        yield file
    finally:
        await form.close()


@router.post("/api/files/upload", openapi_extra={"requestBody": {
    "required": True,
    "content": {"multipart/form-data": {"schema": {
        "type": "object", "required": ["file"],
        "properties": {"file": {"type": "string", "format": "binary"}},
    }}},
}})
async def upload_file(
    request: Request,
    file: Annotated[UploadFile, Depends(_workspace_upload)],
    session_id: str = Query(""),
    workdir_name: str = Query(""),
    workspace_id: str = Query(""),
    relative_path: str = Query(""),
):
    max_file_size = _upload_limit()
    filename = os.path.basename(file.filename or "") or "uploaded_file"

    workspace_context = _workspace_context_from_request(
        request,
        workspace_id=str(workspace_id or "").strip(),
        workdir_name=str(workdir_name or "").strip(),
    )
    normalized_session = str(session_id or "").strip()
    workspace_root = None
    session = None
    if normalized_session:
        owner_kwargs = _session_owner_kwargs(workspace_context)
        session = await SessionManager.get(normalized_session, **owner_kwargs)
        if not session:
            raise HTTPException(404, "Session not found")
    else:
        workspace_root = _resolve_user_workdir_path(workspace_context.workspace_id, workspace_context)

    safe_rel = str(relative_path or "").strip().replace("\\", "/")
    if safe_rel.startswith("/") or "/../" in f"/{safe_rel}/" or safe_rel.startswith("../"):
        raise HTTPException(400, "invalid relative_path")

    if configured():
        if session is not None:
            try:
                _, owner, _ = desktop_scope.session_record(normalized_session, directory=session.workdir)
            except desktop_scope.Unavailable as exc:
                raise HTTPException(403, "会话不可用") from exc
            if "execution" in owner or any(w and w != owner["workspace_id"] for w in (workspace_id, workdir_name)):
                raise HTTPException(403, "会话工作区不匹配")
            workspace_context = _workspace_context_from_request(request, workspace_id=owner["workspace_id"])
            workspace_root = Path(session.workdir)
        elif not (workspace_id or workdir_name):
            raise HTTPException(400, "请选择工作区")
        _site_workspace(workspace_root, workspace_context)
        _site_path(workspace_root, "upload/" + (safe_rel or filename))
    if workspace_root is None:
        target_root_path = Path(str(getattr(session, "workdir", "") or "").strip()).resolve()
        workspace_root = _resolve_user_workdir_path(workspace_context.workspace_id, workspace_context)
    else:
        target_root_path = workspace_root
    runtime = ServerState.get_workdir()
    bound = project_files.binding(runtime, workspace_context) if target_root_path == workspace_root else None
    upload_root_path = target_root_path / "upload"
    if not configured():
        upload_root_path = upload_root_path.resolve()
    if not upload_root_path.is_relative_to(target_root_path):
        raise HTTPException(403, "upload path escapes workdir")
    full_path = upload_root_path / (safe_rel or filename)
    if not configured():
        full_path = full_path.resolve()
    if not full_path.is_relative_to(upload_root_path):
        raise HTTPException(403, "upload path escapes workdir")
    if full_path == upload_root_path:
        raise HTTPException(400, "invalid upload filename")

    container_root = (
        str(os.environ.get("TCODE_SANDBOX_CONTAINER_WORKDIR", "/workspace") or "/workspace")
        .rstrip("/")
        or "/workspace"
    )
    total_bytes = 0
    content_hasher = hashlib.sha256()
    with tempfile.NamedTemporaryFile(prefix="tcode-upload-", delete=False) as staging:
        temp_path = Path(staging.name)

    try:
        with open(temp_path, "wb") as f:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > max_file_size:
                    raise _upload_too_large(max_file_size)
                content_hasher.update(chunk)
                f.write(chunk)
        # Publish through pinned directory descriptors; retain the private staging
        # file for the optional desktop project copy.
        from ..runtime.sandbox.macos_native import WorkspaceFileExists

        requested_path = full_path
        while True:
            try:
                with managed_files.publish(target_root_path, full_path, temp_path) as published:
                    full_path = published
                    if bound and bound["access"] == "rw":
                        try:
                            await asyncio.to_thread(
                                project_files.mirror_upload, runtime, workspace_context, bound,
                                full_path.relative_to(target_root_path).as_posix(), temp_path,
                            )
                        except (FileExistsError, WorkspaceFileExists):
                            raise
                        except Exception as exc:
                            _logger.warning("Optional project attachment copy skipped (%s)", type(exc).__name__)
                break
            except (FileExistsError, WorkspaceFileExists):
                full_path = requested_path.with_name(
                    f"{requested_path.stem}-{uuid.uuid4().hex}{requested_path.suffix}"
                )
        temp_path.unlink()
        relative_to_workdir = full_path.relative_to(target_root_path).as_posix()
        container_path = f"{container_root}/{relative_to_workdir}"
        content_sha256 = content_hasher.hexdigest()
        try:
            from ..research import (
                ResearchEventInput,
                ResearchEventSink,
                trace_id_for_turn,
            )

            session_metadata = dict(getattr(session, "metadata", {}) or {})
            active_turn = dict(session_metadata.get("active_turn") or {})
            turn_id = str(active_turn.get("turn_id") or "")
            trace_id = (
                trace_id_for_turn(str(session_id or ""), turn_id)
                if turn_id
                else ""
            )
            ResearchEventSink.append(
                ResearchEventInput(
                    event_type="file.uploaded",
                    tenant_id=str(
                        getattr(session, "tenant_id", "")
                        or workspace_context.tenant_id
                    ),
                    user_id=str(
                        getattr(session, "user_id", "")
                        or workspace_context.user_id
                    ),
                    workspace_id=str(
                        getattr(session, "workspace_id", "")
                        or workspace_context.workspace_id
                    ),
                    session_id=normalized_session,
                    turn_id=turn_id,
                    trace_id=trace_id,
                    actor_type="user",
                    actor_id=str(
                        getattr(session, "user_id", "")
                        or workspace_context.user_id
                    ),
                    source_kind="file_upload",
                    source_id=relative_to_workdir,
                    source_ref=relative_to_workdir,
                    payload={
                        "filename": full_path.name,
                        "relative_path": relative_to_workdir,
                        "container_path": container_path,
                        "size": total_bytes,
                        "content_type": str(file.content_type or ""),
                        "sha256": content_sha256,
                    },
                    privacy_state="private",
                    stable_state_version=content_sha256,
                ),
                workdir=target_root_path.as_posix(),
            )
        except Exception:
            pass
        return {
            "path": container_path if configured() else str(full_path),
            "display_path": container_path,
            "container_path": container_path,
            "relative_path": relative_to_workdir,
            "filename": filename,
            "stored_filename": full_path.name,
            "size": total_bytes,
            "sha256": content_sha256,
            "session_id": normalized_session or None,
            "workdir": container_root if configured() else target_root_path.as_posix(),
            "workdir_name": _workdir_name_from_path(target_root_path.as_posix(), workspace_context),
            "message": "File uploaded successfully",
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, "上传失败" if configured() else f"Upload failed: {str(e)}")
    finally:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass


def _artifact_proxy_endpoint(service_id: str, request: Request):
    from ..artifact_transport import _artifact_endpoint
    from . import personal_artifacts
    from .auth import require_current_user
    try:
        selected = service_id or os.environ.get('TMCP_ARTIFACT_SERVICE_ID', '').strip()
        if not selected and os.environ.get('TMCP_ARTIFACT_SERVICES'):
            raise HTTPException(400, '请为本次上传选择文件服务，或在设置中指定普通上传的默认服务')
        if selected in personal_artifacts.personal_entries():
            actor = require_current_user(request)
            try:
                return personal_artifacts.endpoint(selected, {'tenant_id': actor.tenant_id, 'user_id': actor.user_id})
            except ValueError as exc:
                raise HTTPException(403, str(exc)) from None
        return _artifact_endpoint(service_id)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(400, 'Artifact 服务配置无效或来源未配置') from exc


def _artifact_proxy_result(response, service_id: str):
    from ..artifact_services import bind_artifact_source
    try:
        return bind_artifact_source(response.json(), service_id)
    except ValueError as exc:
        raise HTTPException(502, 'Artifact 响应来源与配置不一致') from exc


async def _artifact_upload_scope(request: Request, session_id: str) -> tuple[str, str, str]:
    """Return workspace, validated session, and per-user upload limiter key."""
    context = _workspace_context_from_request(request)
    normalized_session = str(session_id or "").strip()
    if normalized_session:
        session = await SessionManager.get(
            normalized_session,
            **_session_owner_kwargs(context),
        )
        if session is None:
            raise HTTPException(404, "Session not found")
        workspace_id = str(getattr(session, "workspace_id", "") or context.workspace_id)
    else:
        workspace_id = str(context.workspace_id or "local")
    owner_id = f"{context.tenant_id}:{context.user_id}"
    return workspace_id or "local", normalized_session, owner_id


def _artifact_proxy_error(response, service_id: str) -> HTTPException:
    from .personal_artifacts import personal_entries
    if service_id in personal_entries():
        # Don't proxy provider diagnostics that may contain personal credentials.
        return HTTPException(response.status_code, '个人文件服务拒绝请求或文件不可用')
    try:
        detail = response.json().get("detail")
    except Exception:
        detail = response.text
    return HTTPException(response.status_code, detail or "Artifact service request failed")


async def _forward_artifact(
    request: Request,
    service_id: str,
    method: str,
    endpoint: str,
    *,
    file: UploadFile | None = None,
    **kwargs: Any,
) -> dict:
    import httpx

    selected, base_url, headers = _artifact_proxy_endpoint(service_id, request)
    timeout = 60.0
    if file is not None:
        timeout = float(os.environ.get("TMCP_ARTIFACT_PROXY_TIMEOUT_SECONDS", "900") or 900)
        kwargs["files"] = {"file": (
            file.filename or "artifact.bin",
            file.file,
            file.content_type or "application/octet-stream",
        )}
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.request(method, f"{base_url}{endpoint}", headers=headers, **kwargs)
    if response.is_error:
        raise _artifact_proxy_error(response, selected)
    return _artifact_proxy_result(response, selected)


@router.post("/api/artifacts/upload")
async def upload_artifact(
    request: Request,
    file: UploadFile = File(...),
    session_id: str = Query(""),
    service_id: str = Query(''),
):
    """Stream one browser file to the independent Artifact service."""
    workspace_id, normalized_session, owner_id = await _artifact_upload_scope(request, session_id)
    result = await _forward_artifact(
        request, service_id, "POST", "/api/v1/artifacts",
        file=file, data={"workspace_id": workspace_id, "owner_id": owner_id},
    )
    result["session_id"] = normalized_session or None
    return result


@router.post("/api/artifacts/bundles")
async def create_artifact_bundle(request: Request, payload: dict[str, Any]):
    """Create an uploading Bundle for browser directory upload."""
    workspace_id, normalized_session, owner_id = await _artifact_upload_scope(
        request, str(payload.get("session_id") or "")
    )
    result = await _forward_artifact(
        request, str(payload.get("service_id") or ""), "POST", "/api/v1/bundles",
        json={"workspace_id": workspace_id, "owner_id": owner_id, "name": str(payload.get("name") or "folder")},
    )
    result["session_id"] = normalized_session or None
    return result


@router.put("/api/artifacts/bundles/{bundle_id}/files")
async def upload_artifact_bundle_file(
    request: Request,
    bundle_id: str,
    file: UploadFile = File(...),
    relative_path: str = Query(...),
    session_id: str = Query(""),
    service_id: str = Query(''),
):
    workspace_id, _, owner_id = await _artifact_upload_scope(request, session_id)
    return await _forward_artifact(
        request, service_id, "PUT", f"/api/v1/bundles/{bundle_id}/files",
        file=file, params={"relative_path": relative_path, "workspace_id": workspace_id, "owner_id": owner_id},
    )


@router.post("/api/artifacts/bundles/{bundle_id}/complete")
async def complete_artifact_bundle(
    request: Request, bundle_id: str, payload: dict[str, Any]
):
    workspace_id, _, owner_id = await _artifact_upload_scope(
        request, str(payload.get("session_id") or "")
    )
    return await _forward_artifact(
        request, str(payload.get("service_id") or ""), "POST", f"/api/v1/bundles/{bundle_id}/complete",
        json={"expected_files": payload.get("expected_files"), "workspace_id": workspace_id, "owner_id": owner_id},
    )
