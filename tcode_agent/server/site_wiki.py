"""Site sharing is a browser-only projection. No history, documents, tool or model rights."""
from __future__ import annotations

import sqlite3
from contextlib import closing

from fastapi import HTTPException

from ..desktop_scope import checked
from ..maintenance.runtime import current
from ..sqlite_runtime import connect
from . import auth, workdirs
from .site_identity import membership, principal, require
from .wiki_shares import WikiShareStore, wiki_source_id


def _rows(scope, *, page_id="", page_type="", q="", limit=50, offset=0, status=""):
    """Read exactly the union of the live grants. Apply privacy before count/limit/search."""
    who = principal.get()
    require(who and not who.device)
    with auth._connect() as db:
        viewer = who.check(db)
        require(viewer.tenant_id == scope.tenant_id and membership(db, scope.owner_user_id, scope.tenant_id)
                and scope.source_id == wiki_source_id(scope.tenant_id, scope.owner_user_id, scope.workspace_id), 404)
    directory = workdirs.verified_site_path(scope.tenant_id, scope.owner_user_id, scope.workspace_id)
    source = checked(directory/".tcode/plugins/paper_research_workflow/library/wiki/state/wiki.sqlite3")
    require(source.is_file(), 404)
    # Never boot the owner's plugins, reconcile Markdown or build a vector index
    # while acting for a viewer. A later edit cannot erase an import's origin.
    sql = """ FROM pages p WHERE p.status != 'archived' AND p.archived_at IS NULL
        AND p.origin != 'researchpack_import' AND p.canonical_key NOT LIKE 'researchpack:%'
        AND NOT EXISTS(SELECT 1 FROM revisions r WHERE r.page_id=p.page_id AND r.origin='researchpack_import')
        AND (p.page_id IN (SELECT value FROM json_each(?)) OR
             p.page_type IN (SELECT value FROM json_each(?)))"""
    import json
    params = [json.dumps(sorted(scope.page_ids)), json.dumps(sorted(scope.page_types))]
    for field, value in (("page_id", page_id), ("page_type", page_type), ("status", status)):
        if value:
            sql += " AND p." + field + "=?"
            params.append(value)
    if q:
        sql += " AND instr(lower(title||' '||summary||' '||content),lower(?))>0"
        params.append(q)
    fields = "page_id,page_type,title,summary,status,revision,updated_at"
    if page_id:
        fields += ",content"
    limit, offset = min(200, max(1, limit)), max(0, offset)
    try:
        with closing(connect(source.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            total = db.execute("SELECT COUNT(*)" + sql, params).fetchone()[0]
            pages = [dict(row) for row in db.execute("SELECT " + fields + sql +
                     " ORDER BY updated_at DESC,page_id LIMIT ? OFFSET ?", (*params, limit, offset))]
    except sqlite3.Error as exc:
        raise HTTPException(503, "共享内容暂时无法核实") from exc
    who.check()
    return {"pages": pages, "total": total, "limit": limit, "offset": offset}


def sources(user):
    store = WikiShareStore(str(current().root))
    result = []
    for scope in store.list_accessible_sources(tenant_id=user.tenant_id, grantee_user_id=user.user_id):
        try:
            if not _rows(scope, limit=1)["total"]:
                continue
        except HTTPException as exc:
            if exc.status_code in {403, 404}:
                continue
            raise
        result.append(scope)
    return result


def read(request, source_id, *, search=False, page_id="", **options):
    user = auth.require_current_user(request)
    grants = WikiShareStore(str(current().root))
    scope = grants.resolve_source(tenant_id=user.tenant_id, grantee_user_id=user.user_id, source_id=source_id)
    result = _rows(scope, page_id=page_id, **options)
    if page_id:
        require(result["pages"], 404, "该页面未共享")
        return result["pages"][0] | {"access": {"source_id": source_id, "mode": "shared_read_only",
                                                "read_only": True, "permission": "wiki_read"}}
    if search:
        result["hits"] = [row | {"score": 1, "snippet": row["summary"]} for row in result.pop("pages")]
    return result


def check_collection(user, workspace_id, collection_id, expected):
    row = WikiShareStore(str(current().root)).get_collection(
        tenant_id=user.tenant_id, owner_user_id=user.user_id, workspace_id=workspace_id, collection_id=collection_id)
    require(str(row["updated_at"]) == str(expected), 409, "集合内容已变化，请重新核对后提交")
