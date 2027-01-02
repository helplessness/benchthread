"""Look up previously linked tasks. New submissions belong to the active session only."""

from __future__ import annotations

import asyncio
import re
import sqlite3
from contextlib import closing
from typing import Literal

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import Field

from ..maintenance.runtime import current
from ..protocol.compute import Key
from ..protocol.inference import Strict, digest
from ..providers import site
from ..sqlite_runtime import connect as sqlite_connect
from . import desktop_drafts, desktop_links, workdirs
from .auth import require_current_user
from .desktop_files import Source, _assert

router = APIRouter()


class Operation(Strict):
    action: Literal["sites", "links", "linked", "unlink", "overview"]
    target: Source | None = None
    workspace_id: str = Field(default="", max_length=160)
    session_id: str = Field(default="", max_length=160)
    key: Key | None = None


async def _sites():
    return await site.call("compute-sites") if site.available() else []


def _identity(row):
    return row["instance"], row["tenant"], row["user"]


def _scope(row):
    return digest([row["origin"], *_identity(row)])


def _reconcile(station, row):
    """Only the explicit desktop recovery action may finish a missing local link."""
    path = workdirs.workspace_state_db_path(str(current().root))
    _assert(path.is_file() and path.resolve() == path and path.stat().st_nlink == 1)
    with closing(sqlite_connect(path.as_uri() + "?mode=rw", uri=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        _assert(db.execute("SELECT 1 FROM sqlite_schema WHERE name='desktop_compute_refs'").fetchone())
        result = db.execute(
            """UPDATE desktop_compute_refs SET execution_id=?,state='accepted'
            WHERE subject=? AND request_id=? AND digest=? AND source=? AND target_id=? AND target_version=?
              AND ((state='pending' AND execution_id IS NULL) OR (state='accepted' AND execution_id=?))""",
            (
                row["execution_id"],
                _scope(station),
                row["request_id"],
                row["request_digest"],
                row["origin_ref"],
                row["target_id"],
                row["target_version"],
                row["execution_id"],
            ),
        )
        _assert(result.rowcount == 1, "任务与原提交不一致，请核对站点和账号")


async def _call(target, request_id):
    answer = await site.call("compute", target=target.model_dump(), op="requests/" + request_id)
    _assert(isinstance(answer, dict) and type(answer.get("status")) is int)
    return answer


def _check_receipt(row, station, key=None):
    _assert(
        isinstance(row, dict)
        and row.get("instance_id") == station["instance"]
        and row.get("acceptance") == "accepted"
        and row["attempt"] == 1
        and row["revision"] >= 1
        and re.fullmatch("exec-[a-f0-9]{32}", row["execution_id"])
        and (not key or row["execution_id"] == key),
        "结果与原站点不一致，请重新核对",
    )


@router.post("/compute")
async def desktop_compute(payload: Operation, request: Request, response: Response):
    desktop_drafts.trusted_window(request)
    user = require_current_user(request)
    response.headers["Cache-Control"] = "private, no-store"
    try:
        choices = await _sites()
        if payload.action == "sites":
            return {"sites": [{k: v for k, v in r.items() if k != "user"} for r in choices]}
        if payload.action == "links":
            return desktop_links.list_for_session(user, payload, choices)
        if payload.action == "overview":
            return await asyncio.to_thread(desktop_links.overview, user, choices)
        target = payload.target
        _assert(target)
        station = next(
            (r for r in choices if r["site"] == target.site and r["binding"] == target.binding), None
        )
        _assert(station, "站点账号有变化，请重新选择")
        _assert(payload.key)
        return await desktop_links.resolve(user, payload, station)
    except site.InferenceError as exc:
        raise HTTPException(
            409 if exc.code == "context_stale" else 503, "连接已变化，请回原站点核对任务"
        ) from None
    except (KeyError, TypeError, ValueError, OSError, ImportError, sqlite3.Error, StopIteration):
        raise HTTPException(409, "站点或项目信息已变化，请刷新后核对") from None
