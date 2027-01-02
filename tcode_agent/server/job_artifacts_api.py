"""Job workspaces, actions, artifacts and preview endpoints.

Routes retain their original paths and are registered by app.py.
"""

import asyncio
import json
import mimetypes
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlencode

import aiohttp
from anyio import CancelScope
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, RedirectResponse, Response, StreamingResponse

from . import managed_files
from ._shared import (
    _PREVIEW_TICKET_COOKIE,
    _PREVIEW_TICKET_TTL_SECONDS,
    _job_action_diagnostics,
    _resolve_job_artifact_access,
    _submit_job_action,
)
from .workspace_scope import (
    _workspace_context_from_request,
)
from .job_workspace import (
    board_data,
    _normalize_preview_ports_local,
    _preview_cookie_path,
    _preview_entry_kind_for_path,
    _relative_artifact_path,
)
from .auth import auth_required
from .files_api import _is_unsafe_inline_file
from .job_workspace import (
    _build_job_timeline,
    _build_resubmission_input,
    _build_submit_input_from_job_and_issue,
    _find_related_symphony_issue,
    _load_job_workspace,
    _load_tracker_events,
    _rewrite_preview_location,
    _sign_preview_ticket,
    _verify_preview_ticket,
)
from .schemas import JobActionRequest, JobPreviewTicketRequest

workspace_router = APIRouter()
router = APIRouter()
# Bound JSON parsing. Escaping can expand a 512 KiB text preview up to six times.
_ARTIFACT_JSON_BYTES = 4 * 1024 * 1024
_ARTIFACT_DOWNLOAD_TIMEOUT = aiohttp.ClientTimeout(total=None, connect=30, sock_read=60)
_ARTIFACT_DOWNLOAD_HEADERS = (
    "Content-Type", "Content-Disposition", "Content-Length", "Content-Encoding",
    "Content-Range", "Accept-Ranges", "ETag", "Last-Modified",
)


async def _load_job_for_request(
    job_id: str, request: Request
) -> tuple[dict[str, Any], dict[str, Any]]:
    job, workspace = await _load_job_workspace(job_id)
    if not auth_required():
        return job, workspace
    workspace_context = _workspace_context_from_request(request)
    owner = workspace.get("owner") if isinstance(workspace.get("owner"), dict) else {}
    owner_tenant = str(owner.get("tenant_id") or "").strip()
    owner_user = str(owner.get("subject") or owner.get("user_id") or "").strip()
    owner_workspace = str(workspace.get("workspace_id") or "").strip()
    if not all((owner_tenant, owner_user, owner_workspace)):
        raise HTTPException(404, f"job not found: {job_id}")
    if (
        owner_tenant != workspace_context.tenant_id
        or owner_user != workspace_context.user_id
        or owner_workspace != workspace_context.workspace_id
    ):
        raise HTTPException(404, f"job not found: {job_id}")
    return job, workspace


def _hydrate_job_timeline(job_id: str, workspace: dict[str, Any]) -> dict[str, Any] | None:
    related = _find_related_symphony_issue(workspace)
    related_issue = related.issue if related else None
    if related_issue:
        workspace["issue_identifier"] = str(
            workspace.get("issue_identifier") or related_issue.get("identifier") or ""
        )
        workspace["cancel_actions"] = (
            related_issue.get("cancel_actions")
            if isinstance(related_issue.get("cancel_actions"), list)
            else []
        )
        workspace["issue_state"] = str(related_issue.get("state", "") or "")
        workspace["result_summary"] = str(
            related_issue.get("result_summary", "") or ""
        )
    else:
        workspace.setdefault("cancel_actions", [])
        workspace.setdefault("issue_state", "")
        workspace.setdefault("result_summary", "")
    tracker_events = _load_tracker_events([related]).get((related.workdir, related.task_id), ()) if related else ()
    workspace["lifecycle_status"], workspace["timeline"] = _build_job_timeline(
        job_id, workspace, related_issue, tracker_events=tracker_events,
        tracker_workdir=related.workdir if related else None,
    )
    return related_issue


@workspace_router.get("/api/jobs/{job_id}/workspace")
async def get_job_workspace(job_id: str, request: Request):
    job, workspace = await _load_job_for_request(job_id, request)
    related_issue = await asyncio.to_thread(_hydrate_job_timeline, job_id, workspace)
    workspace.update(await _job_action_diagnostics(
        job_id, job, workspace, related_issue, lifecycle_status=workspace["lifecycle_status"],
    ))

    return {
        "job_id": job_id,
        "workspace": board_data(workspace),
    }


@router.get("/api/jobs/{job_id}/timeline")
async def get_job_timeline(job_id: str, request: Request):
    _, workspace = await _load_job_for_request(job_id, request)
    await asyncio.to_thread(_hydrate_job_timeline, job_id, workspace)
    return {
        "job_id": job_id,
        "lifecycle_status": workspace["lifecycle_status"],
        "timeline": board_data(workspace["timeline"]),
    }


@router.get("/api/jobs/{job_id}/submission")
async def get_job_submission(job_id: str, request: Request):
    job, workspace = await _load_job_for_request(job_id, request)
    related = await asyncio.to_thread(_find_related_symphony_issue, workspace)
    issue = related.issue if related else None
    submit_input = _build_submit_input_from_job_and_issue(job_id, job, issue)
    if not submit_input:
        raise HTTPException(404, "submit payload is not available for this job")

    from .job_replay import replay_denial
    denial = await asyncio.to_thread(replay_denial, job, workspace, issue, submit_input)
    if denial:
        return {"job_id": job_id, "submit_input": board_data(submit_input), "retry_input": None,
                "resume_input": None, "resume_supported": False, "retry_reason": denial, "resume_reason": denial}
    retry_input = _build_resubmission_input(
        submit_input=submit_input,
        source_workspace=workspace,
        lineage_key="retry_of",
        lineage_value=job_id,
    )
    resume_input = None
    if bool(workspace.get("resume_supported", False)) or str(workspace.get("resume_command", "") or "").strip():
        resume_input = _build_resubmission_input(
            submit_input=submit_input,
            source_workspace=workspace,
            lineage_key="resume_of",
            lineage_value=job_id,
        )
        resume_command = str(workspace.get("resume_command", "") or "").strip()
        if resume_command:
            resume_input["command"] = resume_command

    return {
        "job_id": job_id,
        "submit_input": board_data(submit_input),
        "retry_input": board_data(retry_input),
        "resume_input": board_data(resume_input),
        "resume_supported": bool(resume_input),
    }


@router.post("/api/jobs/{job_id}/retry")
async def retry_job(job_id: str, payload: JobActionRequest, request: Request):
    source = await _load_job_for_request(job_id, request)
    result = await _submit_job_action(
        job_id=job_id,
        action="retry",
        reuse_issue=bool(payload.reuse_issue if payload.reuse_issue is not None else True),
        reason=str(payload.reason or "").strip(),
        source=source,
    )
    return board_data(result)


@router.post("/api/jobs/{job_id}/resume")
async def resume_job(job_id: str, payload: JobActionRequest, request: Request):
    source = await _load_job_for_request(job_id, request)
    result = await _submit_job_action(
        job_id=job_id,
        action="resume",
        reuse_issue=bool(payload.reuse_issue if payload.reuse_issue is not None else True),
        reason=str(payload.reason or "").strip(),
        source=source,
    )
    return board_data(result)


async def _read_upstream_prefix(upstream: aiohttp.ClientResponse, limit: int) -> bytes:
    try:
        return await upstream.content.readexactly(limit)
    except asyncio.IncompleteReadError as exc:
        return exc.partial


async def _proxy_remote_artifact_json(
    url: str, params: dict[str, str], *, allow_preview_fallback: bool = False
) -> dict[str, Any] | None:
    try:
        async with aiohttp.ClientSession(auto_decompress=False) as session:
            async with session.get(url, params=params, headers={"Accept-Encoding": "identity"}) as upstream:
                if upstream.status >= 400:
                    body = await _read_upstream_prefix(upstream, 4096)
                else:
                    encoding = upstream.headers.get("Content-Encoding", "identity").strip().lower()
                    if encoding != "identity":
                        if allow_preview_fallback:
                            return None
                        raise HTTPException(502, "Unexpected encoding in remote artifact listing")
                    if (upstream.content_length or 0) > _ARTIFACT_JSON_BYTES:
                        body = None
                    else:
                        body = await _read_upstream_prefix(upstream, _ARTIFACT_JSON_BYTES + 1)
                    if body is None or len(body) > _ARTIFACT_JSON_BYTES:
                        if allow_preview_fallback:
                            return None
                        raise HTTPException(502, "Remote artifact listing exceeds the response size limit")
                try:
                    data = json.loads(body) if body.strip() else {}
                except ValueError as exc:
                    if upstream.status < 400:
                        raise HTTPException(502, "Invalid remote artifact response") from exc
                    data = {}
                if upstream.status >= 400:
                    detail = data.get("detail") if isinstance(data, dict) else None
                    raise HTTPException(upstream.status, str(detail or "Remote artifact request failed"))
                return data if isinstance(data, dict) else {}
    except (aiohttp.ClientError, TimeoutError) as exc:
        raise HTTPException(502, "Remote artifact request failed") from exc


async def _read_legacy_remote_artifact_preview(
    url: str, params: dict[str, str]
) -> tuple[str, int | None, bool]:
    limit = managed_files.TEXT_PREVIEW_BYTES
    headers = {"Range": f"bytes=0-{limit}", "Accept-Encoding": "identity"}
    try:
        async with aiohttp.ClientSession(auto_decompress=False) as session:
            async with session.get(url, params=params, headers=headers) as upstream:
                if upstream.status >= 400:
                    raise HTTPException(upstream.status, "Remote artifact preview failed")
                if upstream.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise HTTPException(502, "Unexpected encoding in remote artifact preview")
                data = await _read_upstream_prefix(upstream, limit + 1)
                size = upstream.content_length
                if upstream.status == 206:
                    total = upstream.headers.get("Content-Range", "").rpartition("/")[2]
                    size = int(total) if total.isascii() and total.isdigit() and len(total) <= 20 else None
                truncated = len(data) > limit or (size is not None and size > len(data))
                if size is None and not truncated:
                    size = len(data)
                return managed_files.decode_text_preview(data, truncated=truncated), size, truncated
    except (aiohttp.ClientError, TimeoutError) as exc:
        raise HTTPException(502, "Remote artifact preview failed") from exc


class _UpstreamStream(StreamingResponse):
    def __init__(
        self, session: aiohttp.ClientSession, upstream: aiohttp.ClientResponse, headers: dict[str, str],
    ):
        self.session = session
        self.upstream = upstream
        super().__init__(
            upstream.content.iter_chunked(64 * 1024),
            status_code=upstream.status,
            headers=headers,
        )

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.upstream.close()
            with CancelScope(shield=True):
                await self.session.close()


async def _proxy_remote_artifact_download(
    url: str, params: dict[str, str], request: Request
) -> StreamingResponse:
    headers = {"Accept-Encoding": "identity"}
    for name in ("Range", "If-Range"):
        if name in request.headers:
            headers[name] = request.headers[name]
    session = aiohttp.ClientSession(auto_decompress=False, timeout=_ARTIFACT_DOWNLOAD_TIMEOUT)
    try:
        upstream = await session.get(url, params=params, headers=headers)
        if upstream.status >= 400:
            body = await _read_upstream_prefix(upstream, 1600)
            detail = body.decode("utf-8", errors="replace")[:400]
            content_range = upstream.headers.get("Content-Range")
            raise HTTPException(
                upstream.status,
                detail or "Remote artifact download failed",
                headers={"Content-Range": content_range} if content_range else None,
            )
        response_headers = {
            name: upstream.headers[name] for name in _ARTIFACT_DOWNLOAD_HEADERS if name in upstream.headers
        }
        return _UpstreamStream(session, upstream, response_headers)
    except BaseException as exc:
        with CancelScope(shield=True):
            await session.close()
        if isinstance(exc, (aiohttp.ClientError, TimeoutError)):
            raise HTTPException(502, "Remote artifact download failed") from exc
        raise


@router.get("/api/jobs/{job_id}/artifacts")
async def list_job_artifacts(
    job_id: str,
    request: Request,
    path: str = Query(default=""),
    root: str = Query(default=""),
):
    _, workspace = await _load_job_for_request(job_id, request)
    artifact_source, target_path, normalized_root = await asyncio.to_thread(
        _resolve_job_artifact_access, workspace,
        root=root,
        path=path,
    )
    remote_base_url = str(artifact_source.get("remote_base_url") or "").strip().rstrip("/")
    if remote_base_url:
        data = await _proxy_remote_artifact_json(
            f"{remote_base_url}/api/jobs/{job_id}/artifacts",
            {key: value for key, value in {"path": path, "root": root}.items() if value},
        ) or {}
        data.setdefault("job_id", job_id)
        data.setdefault("artifact_source", artifact_source)
        return data

    return {
        "job_id": job_id,
        "path": path,
        "root": normalized_root,
        "artifact_source": artifact_source,
        "items": await asyncio.to_thread(_list_local_job_artifacts, target_path, normalized_root),
    }


def _list_local_job_artifacts(target_path: Path | None, root: str) -> list[dict[str, Any]]:
    if target_path is None or not target_path.is_dir():
        raise HTTPException(400, "Artifact path is not a directory")
    items: list[dict[str, Any]] = []
    with os.scandir(target_path) as entries:
        for entry in entries:
            if entry.name in {"__pycache__", "node_modules", ".git", "venv", ".venv"}:
                continue
            directory = entry.is_dir()
            item = {
                "name": entry.name,
                "path": _relative_artifact_path(entry.path, root),
                "type": "directory" if directory else "file",
            }
            if not directory:
                try:
                    item["size"] = entry.stat().st_size
                except OSError:
                    item["size"] = 0
                item["preview_type"] = _preview_entry_kind_for_path(entry.path)
            items.append(item)
    items.sort(key=lambda item: (item["type"] != "directory", str(item["name"]).lower()))
    return items


@router.get("/api/jobs/{job_id}/artifacts/content")
async def get_job_artifact_content(
    job_id: str,
    request: Request,
    path: str = Query(...),
    root: str = Query(default=""),
):
    _, workspace = await _load_job_for_request(job_id, request)
    artifact_source, target_path, normalized_root = await asyncio.to_thread(
        _resolve_job_artifact_access, workspace,
        root=root,
        path=path,
    )
    remote_base_url = str(artifact_source.get("remote_base_url") or "").strip().rstrip("/")
    try:
        if remote_base_url:
            url = f"{remote_base_url}/api/jobs/{job_id}/artifacts"
            params = {key: value for key, value in {"path": path, "root": root}.items() if value}
            data = await _proxy_remote_artifact_json(
                f"{url}/content", params, allow_preview_fallback=True
            )
            if data is not None:
                content = data.get("content")
                if isinstance(content, str):
                    raw = content.encode("utf-8")
                    if len(raw) > managed_files.TEXT_PREVIEW_BYTES:
                        data["content"] = managed_files.decode_text_preview(raw, truncated=True)
                        data["truncated"] = True
                data.setdefault("job_id", job_id)
                data.setdefault("artifact_source", artifact_source)
                data.setdefault("truncated", False)
                return data
            content, size, truncated = await _read_legacy_remote_artifact_preview(
                f"{url}/download", params
            )
            filename = Path(path).name
        else:
            if target_path is None or not target_path.is_file():
                raise HTTPException(404, "Artifact file not found")
            content, size, truncated = await asyncio.to_thread(
                managed_files.read_text_preview, Path(normalized_root), target_path
            )
            filename = target_path.name
    except UnicodeError as exc:
        raise HTTPException(400, "Cannot read artifact file as text") from exc
    return {
        "job_id": job_id,
        "path": path,
        "root": normalized_root,
        "content": content.replace("\r\n", "\n").replace("\r", "\n"),
        "size": size,
        "truncated": truncated,
        "content_type": mimetypes.guess_type(filename)[0] or "text/plain",
        "preview_type": _preview_entry_kind_for_path(filename),
        "artifact_source": artifact_source,
    }


@router.get("/api/jobs/{job_id}/artifacts/download")
async def download_job_artifact(
    job_id: str,
    request: Request,
    path: str = Query(...),
    root: str = Query(default=""),
    inline: Optional[bool] = Query(default=False),
):
    _, workspace = await _load_job_for_request(job_id, request)
    artifact_source, target_path, normalized_root = await asyncio.to_thread(
        _resolve_job_artifact_access, workspace,
        root=root,
        path=path,
    )
    remote_base_url = str(artifact_source.get("remote_base_url") or "").strip().rstrip("/")
    if remote_base_url:
        return await _proxy_remote_artifact_download(
            f"{remote_base_url}/api/jobs/{job_id}/artifacts/download",
            {
                **{key: value for key, value in {"path": path, "root": root}.items() if value},
                "inline": "1" if inline else "0",
            },
            request,
        )

    if target_path is None or not target_path.is_file():
        raise HTTPException(404, "Artifact file not found")

    media_type = mimetypes.guess_type(target_path.name)[0] or "application/octet-stream"
    safe_inline = bool(inline) and not _is_unsafe_inline_file(target_path.name, media_type)
    response = FileResponse(
        path=target_path.as_posix(),
        filename=target_path.name,
        media_type=media_type if safe_inline else "application/octet-stream",
        content_disposition_type="inline" if safe_inline else "attachment",
    )
    return response


@router.post("/api/jobs/{job_id}/preview-ticket")
async def create_job_preview_ticket(job_id: str, payload: JobPreviewTicketRequest, request: Request):
    _, workspace = await _load_job_for_request(job_id, request)
    preview_ports = _normalize_preview_ports_local(workspace.get("preview_ports"))
    if int(payload.port) not in preview_ports:
        raise HTTPException(400, f"preview port is not enabled for job: {payload.port}")

    expires_at = int(time.time()) + _PREVIEW_TICKET_TTL_SECONDS
    ticket = _sign_preview_ticket(job_id, int(payload.port), expires_at)
    return {
        "job_id": job_id,
        "port": int(payload.port),
        "ticket": ticket,
        "expires_at": datetime.utcfromtimestamp(expires_at).isoformat() + "Z",
        "open_url": f"/api/job-preview/{job_id}/{int(payload.port)}?ticket={ticket}",
    }


@router.get("/api/job-preview/{job_id}/{port}")
@router.get("/api/job-preview/{job_id}/{port}/{subpath:path}")
async def proxy_job_preview(
    job_id: str,
    port: int,
    request: Request,
    subpath: str = "",
    ticket: Optional[str] = Query(default=None),
):
    _, workspace = await _load_job_workspace(job_id)
    preview_ports = _normalize_preview_ports_local(workspace.get("preview_ports"))
    if int(port) not in preview_ports:
        raise HTTPException(403, "Preview port is not allowed")

    ticket_value = (ticket or request.cookies.get(_PREVIEW_TICKET_COOKIE) or "").strip()
    if not ticket_value or not _verify_preview_ticket(ticket_value, job_id, port):
        raise HTTPException(401, "Invalid or expired preview ticket")

    filtered_params = []
    for key, value in request.query_params.multi_items():
        if key != "ticket":
            filtered_params.append((key, value))
    query_string = urlencode(filtered_params, doseq=True)

    cookie_path = _preview_cookie_path(job_id, port)
    suffix = f"/{subpath}" if subpath else ""
    if query_string:
        suffix = f"{suffix}?{query_string}"
    if ticket:
        response = RedirectResponse(url=f"{cookie_path}{suffix}", status_code=307)
        _set_preview_cookie(response, cookie_path, ticket_value)
        return response
    return await _stream_job_preview(
        f"http://127.0.0.1:{int(port)}{suffix}", job_id, port,
        request.headers.get("Accept-Encoding") or "identity", ticket_value,
    )


def _set_preview_cookie(response: Response, path: str, ticket_value: str) -> None:
    response.set_cookie(
        key=_PREVIEW_TICKET_COOKIE,
        value=ticket_value,
        max_age=_PREVIEW_TICKET_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        path=path,
    )


async def _stream_job_preview(
    url: str, job_id: str, port: int, accept_encoding: str, ticket_value: str,
) -> StreamingResponse:
    session = aiohttp.ClientSession(auto_decompress=False)
    try:
        upstream = await session.get(url, headers={"Accept-Encoding": accept_encoding}, allow_redirects=False)
        headers = {
            name: upstream.headers[name]
            for name in ("Content-Type", "Content-Encoding", "Content-Length")
            if name in upstream.headers
        }
        if upstream.status < 200 or upstream.status in {204, 304}:
            headers.pop("Content-Length", None)
        if location := upstream.headers.get("Location"):
            headers["Location"] = _rewrite_preview_location(location, job_id, port)
        response = _UpstreamStream(session, upstream, headers)
        _set_preview_cookie(response, _preview_cookie_path(job_id, port), ticket_value)
        return response
    except BaseException as exc:
        with CancelScope(shield=True):
            await session.close()
        if isinstance(exc, (aiohttp.ClientError, TimeoutError)):
            raise HTTPException(502, f"Preview upstream request failed: {exc}") from exc
        raise
