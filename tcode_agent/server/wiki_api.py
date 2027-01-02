"""Paper Wiki HTTP routes. Access policy and background work live in wiki_service."""

import asyncio
import hashlib
import importlib
import io
import json
import mimetypes
import tempfile
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, StreamingResponse

from .wiki_article import article_context
from . import wiki_evidence
from .paper_library_loader import paper_library_module
from .paper_wiki_loader import paper_wiki_module
from .wiki_extraction import (
    MAX_JSON_BYTES, MAX_PDF_BYTES, ORIGIN as PAPER_EXTRACTION, export_measurements,
    prepare_extraction, stage_extraction,
)
from . import site_wiki
from .server_discovery import configured as named_site
from .wiki_shares import WikiShareStore
from ._shared import (
    CurrentUserContext,
    ServerState,
    _request_has_valid_wiki_service_token,
    list_shareable_tenant_members,
    require_current_user,
    resolve_active_tenant_user,
)
from .wiki_service import (
    _paper_wiki_access_for_actor,
    _paper_wiki_access_for_request,
    _paper_wiki_accessible_sources,
    _paper_wiki_filter_proposal_for_scope,
    _paper_wiki_http_error,
    _paper_wiki_plugin_config,
    _paper_wiki_proposal_matches_scope,
    _paper_wiki_require_scoped_page,
    _paper_wiki_scope_kwargs,
    _paper_wiki_search_accessible_for_actor,
    _paper_wiki_store_for_request,
    _paper_wiki_strip_storage_details,
    _schedule_paper_wiki_regeneration,
    _schedule_paper_wiki_vector_rebuild,
)


router = APIRouter()


def _wiki_external_sources():
    module = paper_wiki_module()
    return importlib.import_module(module.__name__ + ".external_sources")


def _wiki_page_has_active_share(page: dict[str, Any], context: Any) -> bool:
    try:
        return WikiShareStore(ServerState.get_workdir()).page_is_shared(
            page, tenant_id=context.tenant_id, owner_user_id=context.user_id, workspace_id=context.workspace_id,
        )
    except Exception:
        return True


@router.post("/api/paper-wiki/extractions/import")
async def paper_wiki_import_extraction(
    request: Request, extraction: UploadFile = File(), pdf: UploadFile = File(),
    workspace_id: str = Form(""),
):
    def import_files():
        raw = extraction.file.read(MAX_JSON_BYTES + 1)
        if len(raw) > MAX_JSON_BYTES:
            raise HTTPException(413, "抽取结果超过 4 MiB")
        try:
            payload = json.loads(raw)
        except (UnicodeError, ValueError) as exc:
            raise ValueError("无法读取抽取结果 JSON") from exc
        with tempfile.TemporaryDirectory(prefix="paper-extraction-", dir=store.root) as directory:
            path = Path(directory) / "source.pdf"
            remaining = MAX_PDF_BYTES
            with path.open("wb") as target:
                while chunk := pdf.file.read(1024 * 1024):
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise HTTPException(413, "PDF 超过 64 MiB")
                    target.write(chunk)
            return prepare_extraction(store, path, payload, actor=context.user_id)

    try:
        store, context = _paper_wiki_store_for_request(request, workspace_id)
        prepared = await asyncio.to_thread(import_files)
        library = _evidence_library(store)
        entity_extraction = paper_wiki_module().entity_extraction
        extracted = await entity_extraction.extract_entity_operations(
            store, library, prepared["trigger_doc_ids"][0],
        )
        prepared["warnings"].extend(entity_extraction.add_entity_findings(prepared["operations"], extracted))
        fingerprint = json.dumps(extracted, ensure_ascii=False, sort_keys=True).encode()
        if any(extracted) or fingerprint:
            prepared["idempotency_key"] += ":" + hashlib.sha256(fingerprint).hexdigest()
        result = await asyncio.to_thread(stage_extraction, store, prepared)
        try:
            await wiki_evidence.schedule(store, library, prepared["trigger_doc_ids"][0], visuals=False,
                                         actor=context.user_id, automatic=True)
        except Exception:
            result.setdefault("warnings", []).append("后台证据同步未启动，请在证据库中重试。")
        return result
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


def _published_measurements(access, page_id: str):
    page = access.store.get_page(page_id, include_history=False)
    _paper_wiki_require_scoped_page(access, page)
    return access.store.live_claims(access.store.article_measurements(page, **_paper_wiki_scope_kwargs(access.scope)))


@router.get("/api/paper-wiki/pages/{page_id}/measurements")
async def paper_wiki_measurements(page_id: str, request: Request, workspace_id: str = "", source_id: str = ""):
    try:
        access = _paper_wiki_access_for_request(request, workspace_id, source_id=source_id)
        rows = await asyncio.to_thread(_published_measurements, access, page_id)
        return {"measurements": _paper_wiki_strip_storage_details(rows) if access.scope else rows}
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.post("/api/paper-wiki/pages/{page_id}/measurements/export")
async def paper_wiki_measurements_export(
    page_id: str, request: Request,
    claim_ids: list[str] = Form(), workspace_id: str = Form(""), source_id: str = Form(""),
):
    try:
        access = _paper_wiki_access_for_request(request, workspace_id, source_id=source_id)
        rows = await asyncio.to_thread(_published_measurements, access, page_id)
        by_id = {row["claim_id"]: row for row in rows}
        ids = list(dict.fromkeys(claim_ids))
        if not ids or any(claim_id not in by_id for claim_id in ids):
            raise HTTPException(409, "部分测量已变更或不可访问，请重新打开条目")
        output = await asyncio.to_thread(export_measurements, [by_id[claim_id] for claim_id in ids])
        return StreamingResponse(
            iter([output.getvalue()]),
            headers={"Content-Disposition": 'attachment; filename="measurements.xlsx"'},
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.get("/api/paper-wiki/shared-sources")
async def paper_wiki_shared_sources(request: Request, since: str = ""):
    actor = require_current_user(request)
    if not named_site():
        return {"sources": _paper_wiki_accessible_sources(actor)}

    # Only readers with the dedicated view open wait here. A site's global
    # stamp never leaves the server, nor do unrelated users' sharing changes.
    from ..maintenance.runtime import current
    from ..maintenance.paths import digest
    last = object()
    for step in range(41):
        stamp = current().scope.get("site_shares")
        if stamp != last or step == 40:
            request.state.sharing_started = stamp
            last = stamp
            scopes = await asyncio.to_thread(site_wiki.sources, actor)
            version = digest([scope.as_dict() for scope in scopes])
            if since != version or step == 40:
                rows = await asyncio.to_thread(_paper_wiki_accessible_sources, actor, visible=scopes)
                return {"sources": rows, "version": version}
        if await request.is_disconnected():
            return {}
        await asyncio.sleep(0.25)


@router.get("/api/paper-wiki/share-context")
async def paper_wiki_share_context(request: Request, workspace_id: str = ""):
    actor = require_current_user(request)
    access = _paper_wiki_access_for_actor(actor, workspace_id, allow_disabled=True)
    share_store = WikiShareStore(ServerState.get_workdir())
    members = [
        item
        for item in list_shareable_tenant_members(
            actor_user_id=actor.user_id,
            tenant_id=actor.tenant_id,
        )
        if str(item.get("user_id") or "") != actor.user_id
    ]
    return {
        "tenant_id": actor.tenant_id,
        "owner_user_id": actor.user_id,
        "workspace_id": access.owner_context.workspace_id,
        "members": members,
        "collections": share_store.list_collections(
            tenant_id=actor.tenant_id,
            owner_user_id=actor.user_id,
            workspace_id=access.owner_context.workspace_id,
        ),
        "shares": share_store.list_owner_shares(
            tenant_id=actor.tenant_id,
            owner_user_id=actor.user_id,
            workspace_id=access.owner_context.workspace_id,
        ),
    }


@router.post("/api/paper-wiki/share-collections")
async def paper_wiki_create_share_collection(payload: dict[str, Any], request: Request):
    actor = require_current_user(request)
    workspace_id = str(payload.get("workspace_id") or "")
    access = _paper_wiki_access_for_actor(actor, workspace_id, allow_disabled=True, require_write=True)
    page_ids = payload.get("page_ids") or []
    if not isinstance(page_ids, list):
        raise HTTPException(400, "page_ids must be a list")
    for page_id in page_ids:
        await asyncio.to_thread(access.store.get_page, str(page_id))
    collection = WikiShareStore(ServerState.get_workdir()).create_collection(
        tenant_id=actor.tenant_id,
        owner_user_id=actor.user_id,
        workspace_id=access.owner_context.workspace_id,
        name=str(payload.get("name") or ""),
        description=str(payload.get("description") or ""),
        page_ids=page_ids,
        actor_user_id=actor.user_id,
    )
    return {"collection": collection}


@router.put("/api/paper-wiki/share-collections/{collection_id}")
async def paper_wiki_update_share_collection(
    collection_id: str, payload: dict[str, Any], request: Request
):
    actor = require_current_user(request)
    workspace_id = str(payload.get("workspace_id") or "")
    access = _paper_wiki_access_for_actor(actor, workspace_id, allow_disabled=True, require_write=True)
    page_ids = payload.get("page_ids") or []
    if not isinstance(page_ids, list):
        raise HTTPException(400, "page_ids must be a list")
    for page_id in page_ids:
        await asyncio.to_thread(access.store.get_page, str(page_id))
    if named_site():
        site_wiki.check_collection(actor, workspace_id, collection_id, payload.get("expected_revision"))
    collection = WikiShareStore(ServerState.get_workdir()).update_collection(
        tenant_id=actor.tenant_id,
        owner_user_id=actor.user_id,
        workspace_id=access.owner_context.workspace_id,
        collection_id=collection_id,
        actor_user_id=actor.user_id,
        name=str(payload.get("name") or ""),
        description=str(payload.get("description") or ""),
        page_ids=page_ids,
    )
    return {"collection": collection}


@router.delete("/api/paper-wiki/share-collections/{collection_id}")
async def paper_wiki_delete_share_collection(
    collection_id: str, request: Request, workspace_id: str = "", expected_revision: str = ""
):
    actor = require_current_user(request)
    access = _paper_wiki_access_for_actor(actor, workspace_id, allow_disabled=True, require_write=True)
    if named_site():
        site_wiki.check_collection(actor, workspace_id, collection_id, expected_revision)
    WikiShareStore(ServerState.get_workdir()).delete_collection(
        tenant_id=actor.tenant_id,
        owner_user_id=actor.user_id,
        workspace_id=access.owner_context.workspace_id,
        collection_id=collection_id,
        actor_user_id=actor.user_id,
    )
    return {"status": "deleted", "collection_id": collection_id}


@router.post("/api/paper-wiki/shares")
async def paper_wiki_grant_share(payload: dict[str, Any], request: Request):
    actor = require_current_user(request)
    workspace_id = str(payload.get("workspace_id") or "")
    access = _paper_wiki_access_for_actor(actor, workspace_id, require_write=True)
    target_type = str(payload.get("target_type") or "").strip()
    target_id = str(payload.get("target_id") or "").strip()
    if target_type == "page":
        await asyncio.to_thread(access.store.get_page, target_id)
    elif target_type == "entity_type":
        matching = await asyncio.to_thread(
            access.store.list_pages,
            page_type=target_id,
            include_archived=True,
            limit=1,
        )
        approved = await asyncio.to_thread(access.store.list_entity_types)
        known_types = {str(item.get("type_id") or "") for item in approved.get("types") or []}
        if int(matching.get("total") or 0) == 0 and target_id not in known_types:
            raise HTTPException(404, "Wiki entity type not found")
    grantees = payload.get("grantee_user_ids") or []
    if not isinstance(grantees, list):
        raise HTTPException(400, "grantee_user_ids must be a list")
    active_members = {
        str(item.get("user_id") or "")
        for item in list_shareable_tenant_members(
            actor_user_id=actor.user_id,
            tenant_id=actor.tenant_id,
        )
    }
    requested = {str(item or "").strip() for item in grantees if str(item or "").strip()}
    invalid = sorted(requested - active_members)
    if invalid:
        raise HTTPException(400, "All grantees must be active members of the current tenant")
    if named_site() and target_type == "collection":
        site_wiki.check_collection(actor, workspace_id, target_id, payload.get("expected_revision"))
    shares = WikiShareStore(ServerState.get_workdir()).grant(
        tenant_id=actor.tenant_id,
        owner_user_id=actor.user_id,
        workspace_id=access.owner_context.workspace_id,
        target_type=target_type,
        target_id=target_id,
        grantee_user_ids=requested,
        actor_user_id=actor.user_id,
    )
    return {"shares": shares, "count": len(shares)}


@router.delete("/api/paper-wiki/shares/{share_id}")
async def paper_wiki_revoke_share(
    share_id: str, request: Request, workspace_id: str = ""
):
    actor = require_current_user(request)
    access = _paper_wiki_access_for_actor(actor, workspace_id, allow_disabled=True, require_write=True)
    WikiShareStore(ServerState.get_workdir()).revoke(
        tenant_id=actor.tenant_id,
        owner_user_id=actor.user_id,
        workspace_id=access.owner_context.workspace_id,
        share_id=share_id,
        actor_user_id=actor.user_id,
    )
    return {"status": "revoked", "share_id": share_id}


@router.get("/api/paper-wiki/search-accessible")
async def paper_wiki_search_accessible(
    request: Request,
    q: str = "",
    workspace_id: str = "",
    limit: int = 8,
    include_archived: bool = False,
):
    try:
        return await _paper_wiki_search_accessible_for_actor(
            require_current_user(request),
            workspace_id=workspace_id,
            browser=request,
            query=q,
            limit=limit,
            include_archived=include_archived,
        )
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


def _require_wiki_service_actor(payload: dict[str, Any], request: Request) -> CurrentUserContext:
    if not _request_has_valid_wiki_service_token(request):
        raise HTTPException(401, "Valid Wiki service token is required")
    tenant_id = str(payload.get("tenant_id") or "").strip()
    user_id = str(payload.get("user_id") or "").strip()
    if not tenant_id or not user_id:
        raise HTTPException(400, "tenant_id and user_id are required")
    return resolve_active_tenant_user(tenant_id=tenant_id, user_id=user_id)


@router.post("/api/paper-wiki/service/search")
async def paper_wiki_service_search(payload: dict[str, Any], request: Request):
    """Trusted external-Agent search, constrained to one active user's access graph."""

    try:
        actor = _require_wiki_service_actor(payload, request)
        return await _paper_wiki_search_accessible_for_actor(
            actor,
            workspace_id=str(payload.get("workspace_id") or ""),
            query=str(payload.get("query") or payload.get("q") or ""),
            limit=int(payload.get("limit") or 8),
            include_archived=bool(payload.get("include_archived", False)),
        )
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.post("/api/paper-wiki/service/pages/{page_id}")
async def paper_wiki_service_page(
    page_id: str, payload: dict[str, Any], request: Request
):
    """Trusted external-Agent page read with the same revocation checks as the UI."""

    try:
        actor = _require_wiki_service_actor(payload, request)
        access = _paper_wiki_access_for_actor(
            actor,
            str(payload.get("workspace_id") or ""),
            source_id=str(payload.get("source_id") or ""),
        )
        page = await asyncio.to_thread(
            access.store.get_page,
            page_id,
            include_history=bool(payload.get("include_history", False)),
        )
        _paper_wiki_require_scoped_page(access, page)
        # Filesystem materialization details are never part of the service API.
        page["claims"] = await asyncio.to_thread(access.store.live_claims, page.get("claims") or [])
        for claim in page["claims"]:
            claim["support_status"] = claim["effective_support_status"]
        page = _paper_wiki_strip_storage_details(page)
        page["access"] = (
            {**access.scope.as_dict(), "mode": "shared_read_only"}
            if access.scope
            else {
                "mode": "owner",
                "read_only": False,
                "workspace_id": access.owner_context.workspace_id,
            }
        )
        return page
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.get("/api/paper-wiki/stats")
async def paper_wiki_stats(
    request: Request, workspace_id: str = "", source_id: str = ""
):
    try:
        access = _paper_wiki_access_for_request(
            request,
            workspace_id,
            source_id=source_id,
            allow_disabled=True,
        )
        store = access.store
        result = await asyncio.to_thread(
            store.stats_for_scope,
            **_paper_wiki_scope_kwargs(access.scope),
        ) if access.scope else await asyncio.to_thread(store.stats)
        config = _paper_wiki_plugin_config(store.workdir)
        result["enabled"] = bool(config.get("__plugin_enabled__", False)) and bool(
            config.get("library_wiki_enabled", True)
        )
        result["features"] = {
            "regeneration_enabled": bool(
                config.get("library_wiki_regeneration_enabled", True)
            ),
            "markdown_sync_enabled": bool(
                config.get("library_wiki_markdown_sync_enabled", True)
            ),
            "markdown_sync_interval_seconds": max(
                2,
                min(
                    300,
                    int(config.get("library_wiki_markdown_sync_interval_seconds", 5) or 5),
                ),
            ),
            "vector_search_enabled": bool(
                config.get("library_wiki_vector_search_enabled", True)
            ),
        }
        result["access"] = (
            {**access.scope.as_dict(), "mode": "shared_read_only"}
            if access.scope
            else {
                "mode": "owner",
                "read_only": False,
                "workspace_id": access.owner_context.workspace_id,
            }
        )
        if (
            not access.read_only
            and result["enabled"]
            and (result.get("vector") or {}).get("enabled")
            and (result.get("vector") or {}).get("available")
            and (result.get("vector") or {}).get("dirty")
        ):
            vector_job = _schedule_paper_wiki_vector_rebuild(
                store,
                actor="wiki_stats",
            )
            result["vector_job_id"] = vector_job.get("job_id")
        return result
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.get("/api/paper-wiki/auto-updates")
async def paper_wiki_auto_updates(request: Request, workspace_id: str = "", source_id: str = ""):
    try:
        access = _paper_wiki_access_for_request(request, workspace_id, source_id=source_id)
        if access.scope:
            return {"updates": [], "count": 0}
        return await asyncio.to_thread(access.store.recent_auto_updates, limit=10)
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.post("/api/paper-wiki/auto-updates/{event_id}/undo")
async def paper_wiki_undo_auto_update(event_id: str, payload: dict[str, Any], request: Request):
    try:
        access = _paper_wiki_access_for_request(
            request, str(payload.get("workspace_id") or ""),
            source_id=str(payload.get("source_id") or ""),
        )
        if access.scope or access.read_only:
            raise HTTPException(403, "共享只读来源不能撤销自动更新")
        page = await asyncio.to_thread(
            access.store.undo_auto_update, event_id, actor=access.owner_context.user_id,
        )
        return page
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.post("/api/paper-wiki/sources/infer")
async def infer_wiki_source_row(payload: dict[str, Any], request: Request):
    try:
        access = _paper_wiki_access_for_request(
            request, str(payload.get("workspace_id") or ""),
            source_id=str(payload.get("source_id") or ""),
        )
        if access.scope or access.read_only:
            raise HTTPException(403, "共享只读来源不能推断资料位置")
        return await asyncio.to_thread(
            access.store.infer_file_source_row, str(payload.get("statement") or ""),
        )
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.post("/api/paper-wiki/sources/suggest")
async def suggest_wiki_source_claim(payload: dict[str, Any], request: Request):
    try:
        access = _paper_wiki_access_for_request(
            request, str(payload.get("workspace_id") or ""),
            source_id=str(payload.get("source_id") or ""),
        )
        if access.scope or access.read_only:
            raise HTTPException(403, "共享只读来源不能生成资料结论")
        store = access.store
        external = _wiki_external_sources()
        meta = await asyncio.to_thread(
            external.normalize_file_source,
            {
                "kind": "file",
                "path": str(payload.get("path") or ""),
                "locator": str(payload.get("locator") or ""),
                "quote": str(payload.get("quote") or ""),
                "title": str(payload.get("title") or ""),
            },
            workdir=str(store.workdir),
            actor=access.owner_context.user_id,
        )
        page_title = ""
        page_id = str(payload.get("page_id") or "").strip()
        if page_id:
            try:
                page_title = str(store.get_page(page_id).get("title") or "")
            except Exception:
                page_title = ""
        headers = payload.get("headers")
        result = await external.suggest_file_claim(
            str(store.workdir),
            page_title=page_title,
            source_title=meta.get("title", ""),
            headers=[str(item) for item in headers] if isinstance(headers, list) else [],
            row_text=meta.get("quote", ""),
            existing=str(payload.get("existing") or ""),
        )
        return result
    except HTTPException:
        raise
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.post("/api/paper-wiki/sources/files")
async def upload_wiki_source_file(
    request: Request,
    file: UploadFile = File(...),
    workspace_id: str = Form(""),
):
    try:
        access = _paper_wiki_access_for_request(request, workspace_id)
        if access.scope or access.read_only:
            raise HTTPException(403, "共享只读来源不能上传资料")
        external = _wiki_external_sources()
        raw = file.file.read(external.MAX_FILE_BYTES + 1)
        if len(raw) > external.MAX_FILE_BYTES:
            raise HTTPException(413, f"文件不能超过 {external.MAX_FILE_BYTES // (1024 * 1024)} MB")
        meta = await asyncio.to_thread(
            external.store_uploaded_file, str(access.store.workdir), file.filename or "upload", raw,
        )
        path = Path(str(access.store.workdir)) / meta["path"]
        preview = await asyncio.to_thread(external.preview_file_source, path, limit=200)
        indexed = await asyncio.to_thread(
            access.store.index_file_source_rows,
            source_id=meta["sha256"], path=meta["path"], title=meta["title"],
            rows=external.iter_file_source_rows(path, limit=50_000),
        )
        return {**meta, "preview": preview, "indexed_rows": indexed}
    except HTTPException:
        raise
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.get("/api/paper-wiki/sources/search")
async def search_wiki_source_rows(
    request: Request,
    q: str = "",
    source_id: str = "",
    workspace_id: str = "",
    source: str = "",
):
    try:
        access = _paper_wiki_access_for_request(
            request, workspace_id, source_id=source,
        )
        return await asyncio.to_thread(
            access.store.search_file_source_rows, q, source_id=source_id, limit=20,
        )
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.post("/api/paper-wiki/sources/stage")
async def stage_wiki_source_file(payload: dict[str, Any], request: Request):
    try:
        access = _paper_wiki_access_for_request(
            request, str(payload.get("workspace_id") or ""),
            source_id=str(payload.get("source_id") or ""),
        )
        if access.scope or access.read_only:
            raise HTTPException(403, "共享只读来源不能提交资料")
        store = access.store
        external = _wiki_external_sources()
        page_id = str(payload.get("page_id") or "").strip()
        revision = int(payload.get("revision") or 0)
        statement = str(payload.get("statement") or "").strip()
        if not page_id or revision < 1 or not statement:
            raise HTTPException(400, "请选择页面并填写结论")
        page = await asyncio.to_thread(store.get_page, page_id)
        meta = await asyncio.to_thread(
            external.normalize_file_source,
            {
                "kind": "file",
                "path": str(payload.get("path") or ""),
                "locator": str(payload.get("locator") or ""),
                "quote": str(payload.get("quote") or ""),
                "title": str(payload.get("title") or ""),
            },
            workdir=str(store.workdir),
            actor=access.owner_context.user_id,
        )
        from ..evidence import EvidenceStore

        record = await asyncio.to_thread(
            external.file_evidence, meta, statement,
            workdir=str(store.workdir), actor=access.owner_context.user_id,
        )
        await asyncio.to_thread(EvidenceStore.upsert, record, workdir=str(store.workdir))
        evidence_id = record.evidence_id
        section = str(payload.get("section") or "").strip()
        proposal = await asyncio.to_thread(
            store.stage_conversation_claim,
            page_id=page_id, revision=revision, claim_id="",
            statement=statement, evidence_ids=[evidence_id],
            actor=access.owner_context.user_id, source_kind="file", source_meta=meta,
            entity_section=section,
            profile_fields=payload.get("fields") if isinstance(payload.get("fields"), dict) else None,
        )
        proposal_id = str(proposal.get("proposal_id") or "")
        auto, reason = await asyncio.to_thread(
            external.auto_append_file, store, page, proposal, payload, meta,
            actor=access.owner_context.user_id, owner=access.owner_context.user_id,
            shared=lambda target: _wiki_page_has_active_share(target, access.owner_context),
        )
        if auto:
            return {
                "proposal_id": proposal_id, "status": "auto_applied",
                "page_title": auto["page"]["title"], "statement": statement,
            }
        await asyncio.to_thread(store.add_proposal_warning, proposal_id, reason)
        return {
            "proposal_id": proposal_id,
            "status": str(proposal.get("status") or "pending_review"),
            "statement": statement,
            "reason": reason,
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.get("/api/paper-wiki/storage")
async def paper_wiki_storage(request: Request, workspace_id: str = "", source_id: str = ""):
    try:
        access = _paper_wiki_access_for_request(request, workspace_id, source_id=source_id)
        if access.scope:
            return {"file_evidence_count": 0, "auto_captured_count": 0,
                    "unreferenced_auto_count": 0, "file_bytes": 0, "evidence_bytes": 0,
                    "quota_bytes": 0, "ttl_days": 0, "files": []}
        result = await asyncio.to_thread(access.store.maybe_cleanup_file_evidence)
        return result.get("storage") or await asyncio.to_thread(access.store.file_evidence_storage)
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.post("/api/paper-wiki/storage/cleanup")
async def paper_wiki_cleanup_storage(payload: dict[str, Any], request: Request):
    try:
        access = _paper_wiki_access_for_request(
            request, str(payload.get("workspace_id") or ""),
            source_id=str(payload.get("source_id") or ""),
        )
        if access.scope or access.read_only:
            raise HTTPException(403, "共享只读来源不能清理存储")
        return await asyncio.to_thread(
            access.store.cleanup_file_evidence,
            ttl_days=int(payload.get("ttl_days") or 30),
            quota_bytes=int(payload.get("quota_bytes") or 2 * 1024 * 1024 * 1024),
        )
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.get("/api/paper-wiki/entity-types")
async def paper_wiki_entity_types(
    request: Request, workspace_id: str = "", source_id: str = "", include_all: bool = False
):
    try:
        access = _paper_wiki_access_for_request(
            request, workspace_id, source_id=source_id
        )
        if access.scope:
            return await asyncio.to_thread(
                access.store.list_entity_types_for_scope,
                **_paper_wiki_scope_kwargs(access.scope),
            )
        return await asyncio.to_thread(access.store.list_entity_types, include_all=include_all)
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.post("/api/paper-wiki/entity-types")
async def request_entity_type(payload: dict[str, Any], request: Request):
    try:
        store, context = _paper_wiki_store_for_request(request, str(payload.get("workspace_id") or ""))
        return await asyncio.to_thread(store.save_entity_type, str(payload.get("type_id") or ""), str(payload.get("display_name") or ""), actor=context.user_id)
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.get("/api/paper-wiki/entity-types/background")
async def get_entity_background(request: Request, workspace_id: str = ""):
    try:
        store, _ = _paper_wiki_store_for_request(request, workspace_id)
        return {"enabled": await asyncio.to_thread(store.entity_background_enabled)}
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.put("/api/paper-wiki/entity-types/background")
async def set_entity_background(payload: dict[str, Any], request: Request):
    try:
        store, context = _paper_wiki_store_for_request(request, str(payload.get("workspace_id") or ""))
        enabled = await asyncio.to_thread(
            store.set_entity_background_enabled, bool(payload.get("enabled")), actor=context.user_id,
        )
        return {"enabled": enabled}
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.post("/api/paper-wiki/entity-types/{type_id}/review")
async def review_entity_type(type_id: str, payload: dict[str, Any], request: Request):
    try:
        store, context = _paper_wiki_store_for_request(request, str(payload.get("workspace_id") or ""))
        return await asyncio.to_thread(store.review_entity_type, type_id, str(payload.get("status") or ""), actor=context.user_id, reason=str(payload.get("reason") or ""), expected_status=str(payload.get("expected_status") or ""))
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


def _finish_purge(store, result, actor):
    """An index job failure must not turn a committed deletion into a failed one."""
    try:
        result["vector_job_id"] = _schedule_paper_wiki_vector_rebuild(store, actor=actor).get("job_id")
    except Exception as exc:
        result["vector_job_id"] = ""
        result.setdefault("cleanup_warnings", []).append(
            f"Failed to schedule vector index refresh: {type(exc).__name__}"
        )
    if result.get("cleanup_warnings"):
        print("[paper_wiki] purge cleanup warnings: " + "; ".join(result["cleanup_warnings"]))
    return result


@router.delete("/api/paper-wiki/entity-types/{type_id}")
async def delete_entity_type(
    type_id: str, request: Request, workspace_id: str = "",
    delete_pages: bool = False, confirmation: str = "", delete_token: str = "",
):
    try:
        store, context = _paper_wiki_store_for_request(request, workspace_id)
        pages, version = await asyncio.to_thread(
            store.prepare_type_deletion, type_id, actor=context.user_id,
            delete_pages=delete_pages, confirmation=confirmation, delete_token=delete_token,
        )
        shares = WikiShareStore(ServerState.get_workdir())
        owner = dict(tenant_id=context.tenant_id, owner_user_id=context.user_id,
                     workspace_id=context.workspace_id, actor_user_id=context.user_id)
        failed, warnings = [], []
        try:
            for item in pages:
                page_id = item["page_id"]
                try:
                    revision = item["revision"]
                    if item["status"] != "archived":
                        archived = await asyncio.to_thread(
                            store.archive_page, page_id, actor=context.user_id,
                            expected_revision=revision, refresh_indexes=False,
                        )
                        revision = archived["revision"]
                    await asyncio.to_thread(shares.purge_page_references, page_id=page_id, **owner)
                    purged = await asyncio.to_thread(
                        store.purge_page, page_id, actor=context.user_id, expected_revision=revision,
                        expected_notes=item, refresh_indexes=False,
                    )
                    warnings.extend(f"{page_id}: {msg}" for msg in purged["cleanup_warnings"])
                except Exception as exc:
                    failed.append({"page_id": page_id, "error": f"{type(exc).__name__}: {exc}"})
        finally:
            if pages:
                warnings.extend(await asyncio.to_thread(store.refresh_purge_indexes))
        result = {
            "status": "partial", "type_id": type_id, "type_deleted": False,
            "deleted_pages": len(pages) - len(failed), "failed_pages": failed, "cleanup_warnings": warnings,
        }
        if failed:
            result["message"] = "部分页面删除失败，请检查剩余页面后重试"
        else:
            try:
                result["share_cleanup"] = await asyncio.to_thread(shares.purge_type_references, type_id=type_id, **owner)
                result.update(await asyncio.to_thread(
                    store.delete_entity_type, type_id, actor=context.user_id, expected_updated_at=version,
                ))
                result.update(status="deleted", type_deleted=True)
            except Exception as exc:
                if not pages:
                    raise
                result["message"] = "页面已删除，但类型未能删除，请重新核对类型和共享状态"
                warnings.append(f"Failed to finalize type deletion: {type(exc).__name__}")
        return _finish_purge(store, result, context.user_id) if pages else result
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.put("/api/paper-wiki/entity-types/{type_id}/extraction")
async def save_entity_extraction(type_id: str, payload: dict[str, Any], request: Request):
    try:
        store, context = _paper_wiki_store_for_request(request, str(payload.get("workspace_id") or ""))
        return await asyncio.to_thread(store.save_entity_extraction, type_id, payload.get("rule"), actor=context.user_id)
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


_generating_background: set[tuple[Path, str]] = set()


@router.post("/api/paper-wiki/pages/{page_id}/background")
async def generate_page_background(
    page_id: str, request: Request, workspace_id: str = "", confirmed_revision: int | None = None,
):
    try:
        store, context = _paper_wiki_store_for_request(request, workspace_id)
        key = (store.db_path, page_id)
        if key in _generating_background:
            raise HTTPException(409, "这个条目正在生成基础知识，请稍后查看。")
        _generating_background.add(key)
        try:
            return await _stage_page_background(store, context, page_id, confirmed_revision)
        finally:
            _generating_background.discard(key)
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


async def _stage_page_background(store, context, page_id: str, confirmed_revision: int | None):
    page = await asyncio.to_thread(store.get_page, page_id, include_history=False)
    if page["status"] == "archived" or page["page_type"] == "paper":
        raise HTTPException(409, "归档页面和论文页不支持模型基础知识补充")
    for pending in await asyncio.to_thread(store.pending_changes_for_page, page):
        if pending.get("background_count"):
            return {**pending, "existing": True}
    has_background = any(
        (claim.get("scope") or {}).get("source_kind") == "model_knowledge" for claim in page["claims"]
    )
    if (has_background or confirmed_revision is not None) and confirmed_revision != page["revision"]:
        raise HTTPException(409, "本页已有基础知识或版本已变化，请重新打开条目并确认是否再次生成。")
    background = importlib.import_module(paper_wiki_module().__name__ + ".background")
    item = {"key": page["canonical_key"], "name": page["title"], "type": page["page_type"],
            "aliases": page.get("aliases") or []}
    try:
        results = await background.generate_background(store.workdir, [item], strict=True)
    except RuntimeError as exc:
        raise HTTPException(503, "基础知识生成失败或超时，请检查当前工作区的模型配置后重试。") from exc
    draft = {key: page[key] for key in ("page_id", "canonical_key", "page_type", "title", "slug", "summary",
             "content", "status", "aliases", "source_doc_ids", "evidence_ids", "origin", "claims")}
    operation = {"type": "upsert_page", "page": draft, "expected_revision": page["revision"]}
    warnings = background.attach_background({"operations": [operation]}, results)
    if not warnings:
        return {"proposal_id": None}
    proposal = await asyncio.to_thread(
        store.stage_proposal, operations=[operation], trigger_kind="entity_background",
        trigger_doc_ids=[], created_by=context.user_id, require_evidence=False, warnings=warnings,
    )
    if proposal["status"] != "pending_review":
        raise HTTPException(409, "生成内容未通过校验，请检查条目后重试。")
    # The store can reuse a different worker's proposal. Report its size,
    # not the number of suggestions returned by this particular model call.
    staged = proposal["operations"][0]["page"]
    return {
        "proposal_id": proposal["proposal_id"],
        "background_count": len(staged["claims"]) - len(page["claims"]),
    }


@router.get("/api/paper-wiki/pages/{page_id}/note-draft")
async def get_note_draft(page_id: str, request: Request, workspace_id: str = ""):
    try:
        store, context = _paper_wiki_store_for_request(request, workspace_id)
        return await asyncio.to_thread(store.note_draft, page_id, actor=context.user_id)
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.put("/api/paper-wiki/pages/{page_id}/note-draft")
async def save_note_draft(page_id: str, payload: dict[str, Any], request: Request):
    try:
        store, context = _paper_wiki_store_for_request(request, str(payload.get("workspace_id") or ""))
        return await asyncio.to_thread(store.note_draft, page_id, actor=context.user_id, content=str(payload.get("content") or ""), base_revision=int(payload.get("base_revision") or 0), expected_revision=int(payload.get("expected_revision") or 0), delete=bool(payload.get("delete", False)))
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.get("/api/paper-wiki/pages")
async def paper_wiki_pages(
    request: Request,
    workspace_id: str = "",
    status: str = "",
    page_type: str = "",
    include_archived: bool = False,
    limit: int = 50,
    offset: int = 0,
    source_id: str = "",
):
    if source_id and named_site():
        return await asyncio.to_thread(site_wiki.read, request, source_id, status=status, page_type=page_type, limit=limit, offset=offset)
    try:
        access = _paper_wiki_access_for_request(
            request, workspace_id, source_id=source_id
        )
        return await asyncio.to_thread(
            access.store.list_pages,
            status=status,
            page_type=page_type,
            include_archived=include_archived,
            limit=limit,
            offset=offset,
            **_paper_wiki_scope_kwargs(access.scope),
        )
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.get("/api/paper-wiki/search")
async def paper_wiki_search(
    request: Request,
    q: str = "",
    workspace_id: str = "",
    limit: int = 8,
    status: str = "",
    page_type: str = "",
    include_archived: bool = False,
    source_id: str = "",
):
    if source_id and named_site():
        return await asyncio.to_thread(site_wiki.read, request, source_id, q=q, search=True, status=status, page_type=page_type, limit=limit)
    try:
        access = _paper_wiki_access_for_request(
            request, workspace_id, source_id=source_id
        )
        store = access.store
        context = access.owner_context
        config = _paper_wiki_plugin_config(store.workdir)
        if not access.read_only and bool(config.get("library_wiki_markdown_sync_enabled", True)):
            try:
                await asyncio.to_thread(
                    store.reconcile_external_edits,
                    actor=context.user_id,
                    force=False,
                    dry_run=False,
                    max_pages=200,
                )
            except Exception as sync_exc:
                print(
                    "[paper_wiki] search-time Markdown reconcile skipped: "
                    f"{type(sync_exc).__name__}: {sync_exc}"
                )
        if not named_site() and not access.read_only and store.vector_status().get("dirty"):
            _schedule_paper_wiki_vector_rebuild(store, actor="wiki_search")
        result = await asyncio.to_thread(
            store.search,
            q,
            limit=limit,
            status=status,
            page_type=page_type,
            include_archived=include_archived,
            **_paper_wiki_scope_kwargs(access.scope),
        )
        return _paper_wiki_strip_storage_details(result) if access.scope else result
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.get("/api/paper-wiki/pages/{page_id}")
async def paper_wiki_page(
    page_id: str,
    request: Request,
    workspace_id: str = "",
    include_history: bool = False,
    source_id: str = "",
):
    if source_id and named_site():
        return await asyncio.to_thread(site_wiki.read, request, source_id, page_id=page_id)
    try:
        access = _paper_wiki_access_for_request(
            request, workspace_id, source_id=source_id
        )
        page = await asyncio.to_thread(
            access.store.get_page,
            page_id,
            include_history=include_history,
        )
        _paper_wiki_require_scoped_page(access, page)
        page["claims"] = await asyncio.to_thread(access.store.live_claims, page.get("claims") or [])
        if page.get("source_doc_ids"):
            page["article"] = await asyncio.to_thread(
                article_context, access.store, page, owner=not access.scope,
                scope=_paper_wiki_scope_kwargs(access.scope),
            )
        page["relations"] = await asyncio.to_thread(
            access.store.page_relations, page_id, **_paper_wiki_scope_kwargs(access.scope),
        )
        page.update(await asyncio.to_thread(
            access.store.article_reading_links, page, **_paper_wiki_scope_kwargs(access.scope),
        ))
        if access.scope:
            page["access"] = {**access.scope.as_dict(), "mode": "shared_read_only"}
            page = _paper_wiki_strip_storage_details(page)
        else:
            page.update(await asyncio.to_thread(access.store.get_page_user_notes, page_id))
            page["pending_changes"] = await asyncio.to_thread(access.store.pending_changes_for_page, page)
            page["duplicates"] = await asyncio.to_thread(access.store.duplicate_entities, page)
        return page
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.post("/api/paper-wiki/pages/{page_id}/merge")
async def merge_wiki_entities(page_id: str, payload: dict[str, Any], request: Request):
    try:
        store, context = _paper_wiki_store_for_request(request, str(payload.get("workspace_id") or ""))
        return await asyncio.to_thread(
            store.merge_entities, page_id, str(payload.get("source_id") or ""),
            actor=context.user_id, revisions=dict(payload.get("revisions") or {}),
            shared=lambda page: _wiki_page_has_active_share(page, context),
        )
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.post("/api/paper-wiki/pages")
async def paper_wiki_create_page(payload: dict[str, Any], request: Request):
    raise HTTPException(
        403,
        "Paper Wiki pages are Agent-managed; users may edit page notes only",
    )


@router.put("/api/paper-wiki/pages/{page_id}")
async def paper_wiki_update_page(page_id: str, payload: dict[str, Any], request: Request):
    raise HTTPException(
        403,
        "Agent-derived Wiki fields are read-only; use the user-notes endpoint",
    )


@router.get("/api/paper-wiki/pages/{page_id}/entity-links")
async def paper_wiki_entity_links(page_id: str, request: Request, workspace_id: str = "", q: str = ""):
    try:
        store, _ = _paper_wiki_store_for_request(request, workspace_id)
        return await asyncio.to_thread(store.entity_link_options, page_id=page_id, query=q[:500])
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.post("/api/paper-wiki/pages/{page_id}/entity-links")
async def paper_wiki_add_entity_links(page_id: str, payload: dict[str, Any], request: Request):
    try:
        store, context = _paper_wiki_store_for_request(request, str(payload.get("workspace_id") or ""))
        result = await asyncio.to_thread(
            store.add_entity_links, page_id, actor=context.user_id,
            expected_revision=payload.get("revision"), choices=payload.get("links"),
        )
        _schedule_paper_wiki_vector_rebuild(store, actor=context.user_id)
        # A newly saved explicit target might not be in the previous article's
        # allow-list. The reader merges this owner-only response into that view.
        links = await asyncio.to_thread(store.article_reading_links, result)
        result["readable_link_ids"] = links["readable_link_ids"]
        result["pending_changes"] = await asyncio.to_thread(store.pending_changes_for_page, result)
        return result
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.get("/api/paper-wiki/proposals/{proposal_id}/entity-links")
async def paper_wiki_proposal_entity_links(
    proposal_id: str, request: Request, workspace_id: str = "", operation_index: int = 0, q: str = "",
):
    try:
        store, _ = _paper_wiki_store_for_request(request, workspace_id)
        return await asyncio.to_thread(
            store.entity_link_options, proposal_id=proposal_id, operation_index=operation_index, query=q[:500],
        )
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.put("/api/paper-wiki/pages/{page_id}/user-notes")
async def paper_wiki_update_page_user_notes(
    page_id: str,
    payload: dict[str, Any],
    request: Request,
):
    workspace_id = str(payload.get("workspace_id", "") or "").strip()
    expected_revision = payload.get("expected_notes_revision")
    user_notes = payload.get("user_notes", "")
    try:
        store, context = _paper_wiki_store_for_request(request, workspace_id)
        return await asyncio.to_thread(
            store.save_page_user_notes,
            page_id,
            str(user_notes or ""),
            actor=context.user_id,
            expected_revision=(
                int(expected_revision) if expected_revision is not None else None
            ),
        )
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.post("/api/paper-wiki/pages/{page_id}/archive")
async def paper_wiki_archive_page(page_id: str, payload: dict[str, Any], request: Request):
    workspace_id = str(payload.get("workspace_id") or "").strip()
    expected_revision = payload.get("expected_revision")
    try:
        store, context = _paper_wiki_store_for_request(request, workspace_id)
        result = await asyncio.to_thread(
            store.archive_page,
            page_id,
            actor=context.user_id,
            expected_revision=(int(expected_revision) if expected_revision is not None else None),
        )
        result["vector_job_id"] = _schedule_paper_wiki_vector_rebuild(
            store, actor=context.user_id
        ).get("job_id")
        return result
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.delete("/api/paper-wiki/pages/{page_id}")
async def paper_wiki_purge_page(page_id: str, payload: dict[str, Any], request: Request):
    workspace_id = str(payload.get("workspace_id") or "").strip()
    expected_revision = payload.get("expected_revision")
    confirmation = str(payload.get("confirmation") or "").strip()
    if confirmation != "yes":
        raise HTTPException(400, "Enter lowercase yes to confirm permanent deletion")
    try:
        store, context = _paper_wiki_store_for_request(request, workspace_id)
        page = await asyncio.to_thread(store.get_page, page_id)
        if str(page.get("status") or "") != "archived":
            raise HTTPException(409, "Archive the Wiki page before permanently deleting it")
        current_revision = int(page.get("revision") or 0)
        if expected_revision is not None and current_revision != int(expected_revision):
            raise HTTPException(
                409,
                f"page revision conflict: expected {expected_revision}, current {current_revision}",
            )

        # Revoke access first. If the subsequent content purge fails, the page is
        # still archived and recoverable, while no stale share remains active.
        share_cleanup = await asyncio.to_thread(
            WikiShareStore(ServerState.get_workdir()).purge_page_references,
            tenant_id=context.tenant_id,
            owner_user_id=context.user_id,
            workspace_id=context.workspace_id,
            page_id=page_id,
            actor_user_id=context.user_id,
        )
        result = await asyncio.to_thread(
            store.purge_page,
            page_id,
            actor=context.user_id,
            expected_revision=(
                int(expected_revision) if expected_revision is not None else None
            ),
        )
        result["share_cleanup"] = share_cleanup
        return _finish_purge(store, result, context.user_id)
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.post("/api/paper-wiki/pages/{page_id}/restore")
async def paper_wiki_restore_page(page_id: str, payload: dict[str, Any], request: Request):
    workspace_id = str(payload.get("workspace_id") or "").strip()
    expected_revision = payload.get("expected_revision")
    try:
        store, context = _paper_wiki_store_for_request(request, workspace_id)
        result = await asyncio.to_thread(
            store.restore_page,
            page_id,
            actor=context.user_id,
            expected_revision=(int(expected_revision) if expected_revision is not None else None),
        )
        result["vector_job_id"] = _schedule_paper_wiki_vector_rebuild(
            store, actor=context.user_id
        ).get("job_id")
        return result
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.post("/api/paper-wiki/pages/{page_id}/rollback")
async def paper_wiki_rollback_page(page_id: str, payload: dict[str, Any], request: Request):
    workspace_id = str(payload.get("workspace_id") or "").strip()
    try:
        revision = int(payload.get("revision") or 0)
        if revision <= 0:
            raise ValueError("revision must be positive")
        store, context = _paper_wiki_store_for_request(request, workspace_id)
        result = await asyncio.to_thread(
            store.rollback_page,
            page_id,
            revision,
            actor=context.user_id,
        )
        result["vector_job_id"] = _schedule_paper_wiki_vector_rebuild(
            store, actor=context.user_id
        ).get("job_id")
        return result
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.get("/api/paper-wiki/claims/{claim_id}/evidence")
async def paper_wiki_claim_evidence(
    claim_id: str,
    request: Request,
    workspace_id: str = "",
    source_id: str = "",
):
    from ..evidence.presentation import present_evidence_record

    try:
        access = _paper_wiki_access_for_request(
            request, workspace_id, source_id=source_id
        )
        result = await asyncio.to_thread(access.store.claim_evidence, claim_id, expand_source=not access.scope)
        _paper_wiki_require_scoped_page(access, result.get("claim") or {})
        if access.scope and result["claim"].get("page_status") == "archived":
            raise HTTPException(404, "Wiki page not found or no longer shared")
        try:
            from ..evidence.store import EvidenceStore

            await asyncio.to_thread(
                EvidenceStore.touch_many,
                [str(record.get("evidence_id") or "") for record in result.get("evidence") or []],
                workdir=str(access.store.workdir),
            )
        except Exception:
            pass
        result["evidence"] = [
            present_evidence_record(record) for record in result.get("evidence") or []
        ]
        return _paper_wiki_strip_storage_details(result) if access.scope else result
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


def _owner_evidence_only(payload, request):
    if payload.get("source_id") or (request is not None and request.query_params.get("source_id")):
        raise HTTPException(403, "共享 Wiki 只读，不可管理来源工作区的证据。")


def _evidence_library(store, config=None):
    module = paper_library_module()
    settings = _paper_wiki_plugin_config(store.workdir) if config is None else config
    options = {}
    if hasattr(module, "PaperLibraryConfig"):
        keys = ("evidence_context_max_records", "evidence_ensure_max_references",
                "render_page_images", "render_table_images", "render_figure_images",
                "visual_image_dpi", "visual_image_max_dim", "visual_table_padding_px",
                "visual_figure_min_dim", "visual_figure_min_area", "visual_max_pages")
        options["config"] = module.PaperLibraryConfig(**{
            key: settings["library_" + key] for key in keys if "library_" + key in settings
        })
    return module.PaperLibraryStore(library_root=store.library_root, workdir=str(store.workdir), **options)


@router.post("/api/paper-wiki/verification/{action}")
async def verify_wiki_measurements(action: str, payload: dict[str, Any], request: Request):
    from . import wiki_verification as verification

    _owner_evidence_only(payload, request)
    try:
        store, context = _paper_wiki_store_for_request(request, str(payload.get("workspace_id") or ""))
        if action == "scan":
            return await asyncio.to_thread(verification.scan, store, payload)
        if action == "suggest":
            return await verification.suggest(store, _evidence_library(store), payload)
        if action == "apply":
            if payload.get("confirmed") is not True:
                raise HTTPException(400, "请先确认本批修订")
            result = await asyncio.to_thread(
                verification.module(store).apply, store, payload.get("decisions"), actor=context.user_id,
                shared=lambda page: _wiki_page_has_active_share(page, context),
                automatic=payload.get("automatic") is True)
            _schedule_paper_wiki_vector_rebuild(store, actor=context.user_id)
            return result
        raise HTTPException(404, "未知的核验操作")
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.post("/api/paper-wiki/evidence-center/{action}")
async def paper_wiki_evidence_center(action: str, payload: dict[str, Any], request: Request):
    _owner_evidence_only(payload, request)
    try:
        store, actor = _paper_wiki_store_for_request(
            request, str(payload.get("workspace_id") or ""),
            allow_disabled=action in {"list", "detail", "bookmark", "saved", "capture", "answer-sources", "save-sources"})
        if action in {"answer-sources", "save-sources"}:
            side = None
            if payload.get("side_session_id"):
                from .side_chat_context import side_chat_directory
                side = await side_chat_directory(actor, str(payload["side_session_id"]))
            fn = wiki_evidence.answer_sources if action == "answer-sources" else wiki_evidence.save_answer_sources
            return await asyncio.to_thread(fn, store, payload, side=side)
        if action == "answer-pages":
            return await asyncio.to_thread(wiki_evidence.answer_pages, store, payload)
        if action == "propose-answer":
            return await asyncio.to_thread(wiki_evidence.propose_answer, store, actor.user_id, payload)
        offset = max(0, min(10_000_000, int(payload.get("offset") or 0)))
        doc_id = str(payload.get("doc_id") or "").strip()
        if action == "list":
            return await asyncio.to_thread(
                wiki_evidence.inventory, store, _evidence_library(store), query=str(payload.get("query") or ""),
                doc_id=doc_id, status=str(payload.get("status") or ""), offset=offset,
                saved_only=payload.get("saved_only") is True,
                limit=max(1, min(100, int(payload.get("limit") or 20))),
            )
        if action == "capture":
            return await asyncio.to_thread(wiki_evidence.bookmark_source, store, _evidence_library(store), doc_id, payload)
        if action == "saved":
            from ..evidence import EvidenceStore

            return await asyncio.to_thread(EvidenceStore.saved_ids, payload.get("ids"), workdir=str(store.workdir))
        if action == "bookmark":
            from ..evidence import EvidenceStore

            return await asyncio.to_thread(EvidenceStore.bookmark, str(payload.get("evidence_id") or ""),
                                           saved=payload.get("saved"), workdir=str(store.workdir))
        if action == "detail":
            return await asyncio.to_thread(wiki_evidence.detail, store, str(payload.get("evidence_id") or ""), offset=offset)
        if action == "status":
            return await asyncio.to_thread(wiki_evidence.change_status, store, actor.user_id, payload)
        if action == "check":
            return await asyncio.to_thread(wiki_evidence.diagnose, store)
        if action == "repair":
            ids = payload.get("claim_ids")
            if not isinstance(ids, list) or not 1 <= len(ids) <= 50 or not all(isinstance(i, str) for i in ids):
                raise HTTPException(400, "每批请选择 1–50 条结论。")
            return await asyncio.to_thread(wiki_evidence.batch, store, _evidence_library(store), list(dict.fromkeys(ids)))
        if action == "sync":
            return await wiki_evidence.schedule(store, _evidence_library(store), doc_id,
                visuals=payload.get("visuals") is True, actor=actor.user_id)
        raise HTTPException(404, "未知的证据操作。")
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.post("/api/paper-wiki/claims/{claim_id}/repair-evidence")
async def paper_wiki_repair_evidence(claim_id: str, payload: dict[str, Any], request: Request):
    from ..evidence.presentation import present_evidence_record

    try:
        store, _ = _paper_wiki_store_for_request(request, str(payload.get("workspace_id") or ""))

        _owner_evidence_only(payload, request)
        result = await asyncio.to_thread(wiki_evidence.repair, store, _evidence_library(store), claim_id)
        result["evidence"] = [present_evidence_record(record) for record in result["evidence"]]
        return result
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.post("/api/paper-wiki/evidence")
async def paper_wiki_evidence(payload: dict[str, Any], request: Request):
    from ..evidence.presentation import present_evidence_record

    workspace_id = str(payload.get("workspace_id") or "").strip()
    source_id = str(payload.get("source_id") or "").strip()
    evidence_ids = payload.get("evidence_ids") or []
    if not isinstance(evidence_ids, list) or not evidence_ids:
        raise HTTPException(400, "evidence_ids must be a non-empty list")
    try:
        access = _paper_wiki_access_for_request(
            request, workspace_id, source_id=source_id
        )
        if len(evidence_ids) > 500:
            raise HTTPException(413, "每次最多读取 500 条证据，请分批查询。")
        requested_ids = list(dict.fromkeys(str(item) for item in evidence_ids))
        if access.scope:
            allowed = await asyncio.to_thread(
                access.store.allowed_evidence_ids,
                **_paper_wiki_scope_kwargs(access.scope),
            )
            requested_ids = [item for item in requested_ids if item in allowed]
        # A pending proposal has no published claim ID yet. Use only the
        # requested text/value for a read-only locator, never for authorization.
        options = {}
        preview = payload.get("preview")
        if not access.scope and isinstance(preview, dict):
            metric = preview.get("metric")
            options["preview_scope"] = {
                "source_quote": str(preview.get("quote") or "")[:6000],
                "metrics": [{key: str(metric.get(key, ""))[:128] for key in ("metric", "value", "unit")}]
                           if isinstance(metric, dict) else [],
            }
        records = await asyncio.to_thread(
            access.store.evidence_records, requested_ids, limit=500, **options
        )
        found_ids = {
            str(record.get("evidence_id") or "").strip()
            for record in records
            if str(record.get("evidence_id") or "").strip()
        }
        try:
            from ..evidence.store import EvidenceStore

            await asyncio.to_thread(EvidenceStore.touch_many, found_ids, workdir=str(access.store.workdir))
        except Exception:
            pass
        missing_ids = [item for item in requested_ids if item not in found_ids]
        inactive_ids = [r["evidence_id"] for r in records if r["status"] != "active"]
        response = {
            "inactive_evidence_ids": inactive_ids,
            "evidence_ids": requested_ids,
            "requested_evidence_ids": requested_ids,
            "missing_evidence_ids": missing_ids,
            "evidence_state": (
                "none"
                if not requested_ids
                else ("inactive" if inactive_ids else "complete")
                if not missing_ids
                else "partial"
                if found_ids
                else "missing"
            ),
            "evidence": [present_evidence_record(record) for record in records],
        }
        return _paper_wiki_strip_storage_details(response) if access.scope else response
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.get("/api/paper-wiki/evidence/{evidence_id}/images/{image_index}")
async def paper_wiki_evidence_image(
    evidence_id: str,
    image_index: int,
    request: Request,
    workspace_id: str = "",
    source_id: str = "",
):
    from ..evidence.presentation import resolve_evidence_image

    try:
        access = _paper_wiki_access_for_request(
            request, workspace_id, source_id=source_id
        )
        normalized_id = str(evidence_id or "").strip()
        if not normalized_id:
            raise HTTPException(400, "evidence_id is required")
        if access.scope:
            allowed = await asyncio.to_thread(
                access.store.allowed_evidence_ids,
                **_paper_wiki_scope_kwargs(access.scope),
            )
            if normalized_id not in allowed:
                raise HTTPException(404, "Evidence image not found")
        records = await asyncio.to_thread(
            access.store.evidence_records, [normalized_id], limit=1
        )
        if not records:
            raise HTTPException(404, "Evidence not found")
        try:
            target = resolve_evidence_image(
                records[0], image_index, workdir=str(access.store.workdir)
            )
        except (IndexError, FileNotFoundError):
            raise HTTPException(404, "Evidence image not found")
        except PermissionError:
            raise HTTPException(403, "Evidence image is outside the workspace")
        media_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        response = FileResponse(
            target,
            media_type=media_type,
            filename=target.name,
            content_disposition_type="inline",
        )
        response.headers["Cache-Control"] = "private, max-age=300"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.get("/api/paper-wiki/proposals")
async def paper_wiki_proposals(
    request: Request,
    workspace_id: str = "",
    status: str = "",
    limit: int = 50,
    source_id: str = "",
    offset: int = 0,
):
    try:
        access = _paper_wiki_access_for_request(
            request, workspace_id, source_id=source_id
        )
        result = await asyncio.to_thread(
            access.store.list_proposals, status=status, limit=limit, **({"offset": offset} if offset else {})
        )
        if access.scope:
            visible: list[dict[str, Any]] = []
            for summary in list(result.get("proposals") or []):
                proposal = await asyncio.to_thread(
                    access.store.get_proposal, str(summary.get("proposal_id") or "")
                )
                if _paper_wiki_proposal_matches_scope(access.store, proposal, access.scope):
                    filtered = _paper_wiki_filter_proposal_for_scope(
                        access.store, proposal, access.scope
                    )
                    filtered.pop("operations", None)
                    filtered.pop("review_model", None)
                    filtered.pop("applied_operations", None)
                    visible.append(filtered)
            return {"proposals": visible, "count": len(visible), "read_only": True}
        from . import wiki_review
        policy = await asyncio.to_thread(wiki_review.read, access.store, wiki_review.POLICY, wiki_review.DEFAULT_POLICY)
        result["review_mode"] = policy["mode"]
        return result
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.get("/api/paper-wiki/proposals/{proposal_id}")
async def paper_wiki_proposal(
    proposal_id: str,
    request: Request,
    workspace_id: str = "",
    source_id: str = "",
):
    try:
        access = _paper_wiki_access_for_request(
            request, workspace_id, source_id=source_id
        )
        proposal = await asyncio.to_thread(access.store.get_proposal, proposal_id)
        if not _paper_wiki_proposal_matches_scope(access.store, proposal, access.scope):
            raise HTTPException(404, "Wiki proposal not found or no longer shared")
        if access.scope:
            proposal = _paper_wiki_filter_proposal_for_scope(
                access.store, proposal, access.scope
            )
        elif proposal.get("status") in ("pending_review", "deferred") and proposal.get("trigger_kind") in ("paper_ingest", "paper_extraction"):
            from . import wiki_verification
            await asyncio.to_thread(wiki_verification.module(access.store).review.annotate_pending, access.store, proposal)
        return proposal
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.post("/api/paper-wiki/proposals/{proposal_id}/review")
async def wiki_review_action(proposal_id: str, payload: dict[str, Any], request: Request):
    from . import wiki_review
    try:
        if payload.get("source_id") or request.query_params.get("source_id"):
            raise HTTPException(403, "共享来源仅可阅读")
        store, context = _paper_wiki_store_for_request(request, str(payload.get("workspace_id") or ""))
        action = payload.get("action")
        if action == "identity_advice":
            from . import wiki_review_process
            return await wiki_review_process.advise(store, proposal_id, payload)
        if action in {"ignore", "clear", "restore", "restore_all", "undo_clear", "adopt"}:
            result = await asyncio.to_thread(store.review_remainder, proposal_id, context.user_id, payload,
                                            shared=lambda page: _wiki_page_has_active_share(page, context))
            if action == "adopt":
                _schedule_paper_wiki_vector_rebuild(store, actor=context.user_id)
            return result
        if action in {"process", "delegate", "retry_held"}:
            return await wiki_review.start(
                store, proposal_id, context.user_id, payload, library=_evidence_library(store),
                shared=lambda page: _wiki_page_has_active_share(page, context))
        if action == "approve_low":
            result = await asyncio.to_thread(wiki_review.approve_low, store, proposal_id, context.user_id, payload)
            _schedule_paper_wiki_vector_rebuild(store, actor=context.user_id)
            return {k: result.get(k) for k in ("approved_count", "remaining_proposal_id", "applied_page_ids")}
        if action == "resolve_identity":
            return await asyncio.to_thread(
                store.resolve_review_identity, proposal_id, actor=context.user_id,
                expected_hash=payload.get("hash"), key=payload.get("key"),
                fingerprint=payload.get("fingerprint"), choice=payload.get("choice"))
        if action == "resolve_conflicts":
            return await asyncio.to_thread(
                store.resolve_review_conflicts, proposal_id, actor=context.user_id,
                expected_hash=payload.get("hash"), choices=payload.get("choices"))
        if action == "measurements":
            library = _evidence_library(store) if payload.get("mode") == "suggest" else None
            return await wiki_review.measurement_action(store, proposal_id, context.user_id, payload, library=library)
        if action == "revise":
            return await asyncio.to_thread(
                store.revise_review_claim, proposal_id, actor=context.user_id, expected_hash=payload.get("hash"),
                change_id=payload.get("change_id"), statement=payload.get("statement"), target=payload.get("target"))
        if action == "undo":
            result = await asyncio.to_thread(
                store.undo_review_batch, proposal_id, actor=context.user_id,
                expected_approval=str(payload.get("approval_hash") or ""),
                shared=lambda page: _wiki_page_has_active_share(page, context))
            _schedule_paper_wiki_vector_rebuild(store, actor=context.user_id)
            return result
        if action == "read":
            return await asyncio.to_thread(wiki_review.state, store, proposal_id, context.user_id)
        if action == "progress":
            return await asyncio.to_thread(wiki_review.progress, store, proposal_id, context.user_id, payload)
        if action == "save":
            return await asyncio.to_thread(wiki_review.save, store, proposal_id, context.user_id, payload)
        if action == "start":
            return await wiki_review.start(store, proposal_id, context.user_id, payload)
        if action == "cancel":
            return wiki_review.cancel(store, proposal_id, payload.get("job_id"))
        raise HTTPException(400, "未知审核操作")
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.post("/api/paper-wiki/proposals/{proposal_id}/approve")
async def paper_wiki_approve_proposal(
    proposal_id: str,
    payload: dict[str, Any],
    request: Request,
):
    workspace_id = str(payload.get("workspace_id") or "").strip()
    proposal_hash = str(payload.get("proposal_hash") or "").strip()
    if not proposal_hash:
        raise HTTPException(400, "proposal_hash is required")
    try:
        store, context = _paper_wiki_store_for_request(request, workspace_id)
        result = await asyncio.to_thread(
            store.approve_and_apply_proposal,
            proposal_id,
            actor=context.user_id,
            expected_hash=proposal_hash,
            comment=str(payload.get("comment") or ""),
            selection=(payload.get("selection") if isinstance(payload.get("selection"), dict) else None),
            retain_unselected=payload.get("retain_unselected") is True,
            entity_links=payload.get("entity_links"),
        )
        config = _paper_wiki_plugin_config(store.workdir)
        if bool(config.get("library_wiki_lint_after_apply", True)):
            result["lint"] = await asyncio.to_thread(store.lint, persist=True)
        result["vector_job_id"] = _schedule_paper_wiki_vector_rebuild(
            store, actor=context.user_id
        ).get("job_id")
        return result
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.post("/api/paper-wiki/proposals/{proposal_id}/reject")
async def paper_wiki_reject_proposal(
    proposal_id: str,
    payload: dict[str, Any],
    request: Request,
):
    workspace_id = str(payload.get("workspace_id") or "").strip()
    reason = str(payload.get("reason") or "").strip()
    if not reason:
        raise HTTPException(400, "rejection reason is required")
    try:
        store, context = _paper_wiki_store_for_request(request, workspace_id)
        return await asyncio.to_thread(
            store.reject_proposal,
            proposal_id,
            actor=context.user_id,
            reason=reason,
        )
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.post("/api/paper-wiki/proposals/{proposal_id}/regenerate")
async def paper_wiki_regenerate_proposal(
    proposal_id: str,
    payload: dict[str, Any],
    request: Request,
):
    workspace_id = str(payload.get("workspace_id") or "").strip()
    instructions = str(payload.get("instructions") or "").strip()
    try:
        store, context = _paper_wiki_store_for_request(request, workspace_id)
        config = _paper_wiki_plugin_config(store.workdir)
        if not bool(config.get("library_wiki_regeneration_enabled", True)):
            raise ValueError("Paper Wiki LLM regeneration is disabled")
        proposal = await asyncio.to_thread(store.get_proposal, proposal_id)
        if proposal.get("trigger_kind") == PAPER_EXTRACTION:
            raise HTTPException(400, "请修正抽取 JSON 后重新导入，以保留记录的原始字段和归属")
        if proposal.get("trigger_kind") == "conversation_correction":
            raise HTTPException(400, "请重新核对原文证据后提交新的更正提案")
        if any(
            claim.get("origin") == "configured_entity_extraction"
            for operation in proposal.get("operations", [])
            for claim in (operation.get("page") or {}).get("claims", [])
        ):
            raise HTTPException(400, "请更新规则后重新编译论文，以保留原文摘录和实体归属")
        job = _schedule_paper_wiki_regeneration(
            store,
            proposal_id=proposal_id,
            actor=context.user_id,
            instructions=instructions,
        )
        return {
            "status": "queued",
            "job": job,
            "proposal_id": proposal_id,
        }
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.get("/api/paper-wiki/jobs")
async def paper_wiki_jobs(
    request: Request,
    workspace_id: str = "",
    status: str = "",
    limit: int = 30,
    include_active_reviews: bool = False,
):
    try:
        store, _ = _paper_wiki_store_for_request(request, workspace_id)
        from .wiki_review import reconcile
        def jobs():
            result = store.list_jobs(status=status, limit=limit, include_active_reviews=include_active_reviews)
            refreshed = [reconcile(store, j) for j in result["jobs"]]
            result["jobs"] = [j for j in refreshed if not status or j["status"]==status]
            result["count"] = len(result["jobs"])
            return result
        return await asyncio.to_thread(jobs)
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.get("/api/paper-wiki/jobs/{job_id}")
async def paper_wiki_job(job_id: str, request: Request, workspace_id: str = ""):
    try:
        store, _ = _paper_wiki_store_for_request(request, workspace_id)
        from .wiki_review import reconcile
        return await asyncio.to_thread(lambda: reconcile(store,store.get_job(job_id)))
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


_recompiles = {}


@router.post("/api/paper-wiki/recompile")
async def recompile_paper(payload: dict[str, Any], request: Request):
    """Re-run evidence-bound extraction, never rewrite a reviewed document in place."""
    try:
        store, context = _paper_wiki_store_for_request(request, str(payload.get("workspace_id") or ""))
        cfg = _paper_wiki_plugin_config(store.workdir)
        if not cfg.get("__plugin_enabled__", False) or not cfg.get("library_wiki_enabled", True):
            raise HTTPException(403, "研究 Wiki 未启用")
        if payload.get("job_id"):
            previous = await asyncio.to_thread(store.get_job, str(payload["job_id"]))
            if previous["job_type"] != "compile_document" or previous["status"] not in ("cancelled", "failed"):
                raise HTTPException(409, "只能重试已取消或失败的论文抽取")
            doc_id = previous["payload"]["doc_id"]
            subset = previous["payload"].get("subset")
        else:
            previous = await asyncio.to_thread(store.get_proposal, str(payload.get("proposal_id") or ""))
            if previous["trigger_kind"] != "paper_ingest" or len(previous["trigger_doc_ids"]) != 1:
                raise HTTPException(409, "只能重新抽取单篇入库论文")
            doc_id = previous["trigger_doc_ids"][0]
            from .wiki_review import source_subset
            subset = source_subset(store, previous, payload) if payload.get("subset") else None
        return await schedule_document_compile(store, doc_id, context.user_id, cfg, subset=subset)
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


async def schedule_document_compile(store, doc_id, actor, cfg, *, subset=None):
    try:
        library = _evidence_library(store, cfg)
        await asyncio.to_thread(library.get_record, doc_id, sync_evidence=False)
        key = (str(store.library_root), doc_id)
        if key in _recompiles:
            current = store.get_job(_recompiles[key][0])
            if current["payload"].get("subset") != subset:
                raise HTTPException(409,"请等待当前论文抽取完成后再补抽")
            return current
        from .wiki_review import create_owned_job
        job = create_owned_job(store,"compile_document",{"doc_id":doc_id,"subset":subset},"等待抽取")
        job_id = job["job_id"]

        async def run():
            from ..memory.embedding_provider import batch_fallback_budget
            token = batch_fallback_budget.set(8)
            try:
                store.update_job(job_id, status="running", progress=.15, message="正在抽取论文")
                compiler = paper_wiki_module().PaperWikiCompiler(wiki_store=store, library_store=library)
                proposal = await compiler.compile_ingested_document(
                    doc_id, job_id=job_id, created_by=actor, subset=subset,
                    max_pages=min(50, int(cfg.get("library_wiki_max_pages_per_compile") or 12)),
                )
                if not subset:
                    await asyncio.to_thread(library.update_post_commit_stage, doc_id, "wiki", "completed")
                    try:
                        await wiki_evidence.schedule(store, library, doc_id, visuals=False, actor=actor, automatic=True)
                    except Exception:
                        proposal["coverage"].setdefault("warnings", []).append("后台证据同步未启动，请在证据库中重试。")
                incomplete = proposal["coverage"].get("incomplete_chunks", 0)
                message = (f"已生成提案，{incomplete} 个片段未完成，可补抽" if incomplete else "抽取完成，请审核")
                store.update_job(job_id, status="completed", progress=1, message=message,
                                 result={"proposal_id": proposal["proposal_id"], "coverage": proposal["coverage"]})
            except (Exception, asyncio.CancelledError) as exc:
                store.update_job(job_id, status="failed", progress=1,
                                 message=f"抽取未完成（{type(exc).__name__}），请检查模型和原文")
            finally:
                batch_fallback_budget.reset(token)

        from .wiki_review import track
        track(_recompiles, key, store, job_id, run())
        return job
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.post("/api/paper-wiki/jobs/{job_id}/cancel")
async def cancel_wiki_compile(job_id: str, request: Request, workspace_id: str = ""):
    try:
        store, _ = _paper_wiki_store_for_request(request, workspace_id)
        return await asyncio.to_thread(store.cancel_compile, job_id)
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.post("/api/paper-wiki/reconcile")
async def paper_wiki_reconcile(payload: dict[str, Any], request: Request):
    workspace_id = str(payload.get("workspace_id") or "").strip()
    try:
        store, context = _paper_wiki_store_for_request(request, workspace_id)
        config = _paper_wiki_plugin_config(store.workdir)
        if not bool(config.get("library_wiki_markdown_sync_enabled", True)):
            raise ValueError("Paper Wiki Markdown integrity validation is disabled")
        result = await asyncio.to_thread(
            store.reconcile_external_edits,
            actor=context.user_id,
            force=bool(payload.get("force", False)),
            dry_run=bool(payload.get("dry_run", False)),
            max_pages=max(1, min(10_000, int(payload.get("max_pages") or 2000))),
        )
        if int(result.get("changed_count") or 0) > 0:
            result["vector_job_id"] = _schedule_paper_wiki_vector_rebuild(
                store, actor=context.user_id
            ).get("job_id")
        return result
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.get("/api/paper-wiki/vector/status")
async def paper_wiki_vector_status(request: Request, workspace_id: str = ""):
    try:
        store, _ = _paper_wiki_store_for_request(request, workspace_id)
        return await asyncio.to_thread(store.vector_status)
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.post("/api/paper-wiki/vector/rebuild")
async def paper_wiki_vector_rebuild(payload: dict[str, Any], request: Request):
    workspace_id = str(payload.get("workspace_id") or "").strip()
    try:
        store, context = _paper_wiki_store_for_request(request, workspace_id)
        job = _schedule_paper_wiki_vector_rebuild(
            store,
            actor=context.user_id,
            force=bool(payload.get("force", False)),
            force_embeddings=bool(payload.get("force_embeddings", False)),
        )
        return {
            "status": "queued" if job.get("job_id") else str(job.get("status") or "unavailable"),
            "job": job,
        }
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc


@router.post("/api/paper-wiki/lint")
async def paper_wiki_lint(payload: dict[str, Any], request: Request):
    workspace_id = str(payload.get("workspace_id") or "").strip()
    try:
        store, _ = _paper_wiki_store_for_request(request, workspace_id)
        return await asyncio.to_thread(store.lint, persist=True)
    except Exception as exc:
        raise _paper_wiki_http_error(exc) from exc

