"""Local-only site task references. Exactly one outbound submission per local request."""

from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from typing import Literal

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import Field

from ..maintenance.runtime import current
from ..protocol.compute import Action, Key, Submission, input_fact, valid_inputs
from ..protocol.inference import Strict, digest
from ..providers import site
from . import desktop_drafts, desktop_files, desktop_links, project_roots, workdirs
from .auth import require_current_user
from .desktop_files import Project, Source, _assert

router = APIRouter()


class Operation(Strict):
    action: Literal[
        "sites",
        "links",
        "linked",
        "unlink",
        "origin",
        "targets",
        "jobs",
        "request",
        "reconcile",
        "detail",
        "events",
        "artifacts",
        "submit",
        "cancel",
        "decision",
    ]
    target: Source | None = None
    workspace_id: str = Field(default="", max_length=160)
    session_id: str = Field(default="", max_length=160)
    after: int = Field(default=0, ge=0, le=9007199254740991)
    key: Key | None = None
    operation: Key | None = None
    task: Submission | None = None
    decision: Action | None = None
    instruction: str = Field(default="", max_length=4000)
    follow_up: bool = False


async def _sites():
    return await site.call("compute-sites") if site.available() else []


def _identity(row):
    return row["instance"], row["tenant"], row["user"]


def _scope(row):
    return digest([row["origin"], *_identity(row)])


def _prepare(project, station, task, sid, *, instruction="", follow_up=False):
    """Write only minimal correlation data to the native state DB, never into the source directory."""
    project.validate()
    if sid:
        from ..desktop_scope import Unavailable, session_record

        try:
            session_record(sid, directory=str(project.directory), workspace_id=project.owner.workspace_id)
        except Unavailable:
            raise HTTPException(409, "本机会话已变化，请重新选择项目") from None
    _assert(not instruction or (sid and instruction.strip()))
    _assert(not follow_up or (instruction and task.output_contract == "artifact-bundle-v1"))
    stamp = desktop_links.stamp(project, sid) if sid else ""
    attachment = (stamp, digest(instruction) if instruction else "", int(follow_up), task.contract_digest)
    owner = project.owner
    values = (
        _scope(station),
        task.request_id,
        task.checksum(_identity(station)),
        task.origin_ref,
        owner.workspace_id,
        project.generation,
        sid,
        task.target_id,
        task.target_version,
        "site",
    )
    with project_roots.database(str(current().root)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS desktop_compute_refs (
            subject TEXT,request_id TEXT,digest TEXT NOT NULL,source TEXT NOT NULL,
            workspace_id TEXT NOT NULL,generation INTEGER NOT NULL,session_id TEXT NOT NULL,
            target_id TEXT NOT NULL,target_version TEXT NOT NULL,delivery TEXT NOT NULL,
            binding TEXT NOT NULL,execution_id TEXT,state TEXT NOT NULL,created INTEGER NOT NULL,
            PRIMARY KEY(subject,request_id))""")
        desktop_links.install(db)
        previous = db.execute(
            "SELECT * FROM desktop_compute_refs WHERE subject=? AND request_id=?", values[:2]
        ).fetchone()
        if previous:
            _assert(tuple(previous)[:10] == values, "任务编号已使用，请查看原记录")
            if previous["local_task_ref"]:
                _assert(tuple(previous[k] for k in desktop_links.FIELDS) == attachment,
                        "本机任务内容已改变，请核对原任务")
            _assert(previous["state"] != "detached", "已解除关联，请在原站点查看任务")
            # Only a confirmed refusal before acceptance permits an explicit
            # retry of this exact request. Pending/accepted links are lookup-only.
            return bool(
                db.execute(
                    """UPDATE desktop_compute_refs SET state='pending',binding=?
                   WHERE subject=? AND request_id=? AND state='preflight_refused' AND execution_id IS NULL""",
                    (station["binding"], *values[:2]),
                ).rowcount
            )
        db.execute(
            """INSERT INTO desktop_compute_refs
            (subject,request_id,digest,source,workspace_id,generation,session_id,target_id,target_version,
             delivery,binding,execution_id,state,created,local_task_ref,session_stamp,instruction_hash,
             follow_up,contract_digest) VALUES (
             ?,?,?,?,?,?,?,?,?,?,?,NULL,'pending',unixepoch(),?,?,?,?,?)""",
            (*values, station["binding"], desktop_links.identifier(), *attachment),
        )
        return True


def _pending(station):
    path = workdirs.workspace_state_db_path(str(current().root))
    if not path.exists() and not path.is_symlink():
        return []
    _assert(path.resolve() == path and path.is_file() and path.stat().st_nlink == 1)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='desktop_compute_refs'").fetchone():
            return []
        return [
            dict(request_id=r[0], target_id=r[1], request_digest=r[2])
            for r in db.execute(
                """SELECT request_id,target_id,digest FROM desktop_compute_refs
               WHERE subject=? AND state='pending' ORDER BY rowid DESC LIMIT 100""",
                (_scope(station),),
            )
        ]


def _finish(station, task, key, *, refusal="refused"):
    with project_roots.database(str(current().root)) as db, db:
        db.execute(
            """UPDATE desktop_compute_refs SET execution_id=?,state=?
            WHERE subject=? AND request_id=? AND digest=? AND state='pending'""",
            (
                key,
                "accepted" if key else refusal,
                _scope(station),
                task.request_id,
                task.checksum(_identity(station)),
            ),
        )


def _reconcile(station, row):
    """Only the explicit desktop recovery action may finish a missing local link."""
    path = workdirs.workspace_state_db_path(str(current().root))
    _assert(path.is_file() and path.resolve() == path and path.stat().st_nlink == 1)
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db, db:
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


async def _call(target, op, body=None):
    answer = await site.call("compute", target=target.model_dump(), op=op, body=body)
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


async def _submit(payload, user, station):
    task = payload.task
    target = payload.target
    workspace = payload.workspace_id
    _assert(task and workspace and workdirs.sanitize_workdir_name(workspace) == workspace)
    project = Project.get(workdirs.WorkspaceContext(user.tenant_id, user.user_id, workspace))
    contract = await _call(target, "targets/" + task.target_id)
    if contract["status"] != 200:
        return contract
    info = contract["value"]
    expected = {
        k: info[k] for k in ("profile", "target_id", "target_version", "input_schema", "files", "output")
    }
    if "context_revision" in info:
        expected.update(
            context_revision=info["context_revision"], call_context_schema=info["call_context_schema"]
        )
    _assert(
        info["external"]
        and digest(expected) == info["contract_digest"] == task.contract_digest
        and info["target_id"] == task.target_id
        and info["target_version"] == task.target_version
        and info["output"]["contract"] == task.output_contract,
        "站点工具已更新，请重新选择",
    )
    # Accept declared site references only. No model text, host path or ambient file selection.
    _assert(isinstance(info["files"], list) and not task.call_context and not info.get("context_revision"))
    if info["files"]:
        from ..artifact_sdk import sdk

        sdk()
        _assert(valid_inputs(info["files"], info["input_schema"], task, files_only=True),
                "请核对文件类型和顺序")
        seen = {}
        for item in task.inputs:
            key = tuple(sorted(item.ref.items()))
            if key not in seen:
                selection = desktop_files.Action(action="open", target=target, workspace_id=workspace, ref=item.ref)
                channel = await desktop_files._open(selection)
                selection.channel = channel["binding"]
                seen[key] = await desktop_files._info(selection, channel)
            _assert(input_fact(item.pointer, seen[key]) == item.model_dump(), "站点文件已变更，请重新选择")
    else:
        schema = info["input_schema"]
        (field,) = schema["required"]
        prop = schema["properties"][field]
        numbers = task.parameters.get(field)
        _assert(
            prop["type"] == "array"
            and prop["items"]["type"] == "integer"
            and not task.inputs
            and set(task.parameters) == {field}
            and isinstance(numbers, list)
            and 1 <= len(numbers) <= 100
            and all(type(n) is int and abs(n) <= 1000000 for n in numbers),
            "请核对待计算的整数",
        )
    fresh = _prepare(project, station, task, payload.session_id,
                     instruction=payload.instruction, follow_up=payload.follow_up)
    if fresh and payload.instruction:
        try:
            await desktop_links.record_prompt(project, station, payload)
        except BaseException:
            _finish(station, task, None)
            raise
    # Once the local reference exists, loss of the reply or a binding change
    # cannot be treated as a definitive rejection. Recover only by the original key.
    try:
        result = await _call(
            target,
            "jobs" if fresh else "requests/" + task.request_id,
            task.model_dump(exclude_none=True) if fresh else None,
        )
        if result["status"] in (200, 201):
            row = result["value"]
            _check_receipt(row, station)
            _assert(
                row["request_id"] == task.request_id
                and row["request_digest"] == task.checksum(_identity(station))
                and row["origin_ref"] == task.origin_ref
                and row["target_id"] == task.target_id
                and row["target_version"] == task.target_version
            )
            _finish(station, task, row["execution_id"])
        elif (
            fresh
            and result["status"] == 503
            and result.get("acceptance") == "rejected"
            and result.get("request_id") == task.request_id
            and result.get("reason") == "temporarily_unavailable"
        ):
            _finish(station, task, None, refusal="preflight_refused")
        elif fresh and result["status"] in (400, 401, 403, 404, 409, 413, 422, 429, 507):
            _finish(station, task, None)
        return result
    except (site.InferenceError, HTTPException, KeyError, TypeError, ValueError, OSError, sqlite3.Error):
        raise HTTPException(503, "提交结果待确认，请回原站点账号找回任务") from None


@router.post("/compute")
async def manage_desktop_jobs(payload: Operation, request: Request, response: Response):
    """A device login permits management, never implicit use of a site's MCP."""
    if payload.action in ("submit", "targets"):
        desktop_drafts.trusted_window(request)
        require_current_user(request)
        raise HTTPException(403, "请在对应服务器的会话中使用本站工具")
    return await desktop_compute(payload, request, response)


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
        target = payload.target
        _assert(target)
        station = next(
            (r for r in choices if r["site"] == target.site and r["binding"] == target.binding), None
        )
        _assert(station, "站点账号有变化，请重新选择")
        if payload.action in ("linked", "unlink", "origin"):
            return await desktop_links.resolve(user, payload, station)
        if payload.action == "submit":
            return await _submit(payload, user, station)
        key = payload.key
        body = None
        if payload.action == "targets":
            op = "targets"
        elif payload.action == "jobs":
            op = f"jobs?after={payload.after}&limit=10"
        elif payload.action in ("request", "reconcile"):
            _assert(key)
            op = "requests/" + key
        else:
            _assert(key and re.fullmatch("exec-[a-f0-9]{32}", key))
            op = "jobs/" + key
            if payload.action == "cancel":
                _assert(payload.decision and payload.decision.action == "cancel")
                op += "/actions"
                body = payload.decision.model_dump()
            elif payload.action == "decision":
                _assert(payload.operation)
                op += "/actions/" + payload.operation
            elif payload.action != "detail":
                op += "/" + payload.action
        result = await _call(target, op, body)
        if result["status"] == 200:
            value = result["value"]
            if payload.action == "jobs":
                for row in value["jobs"]:
                    _check_receipt(row, station)
                value["pending"] = _pending(station)
                if payload.workspace_id:
                    desktop_links.annotate(user, station, value["jobs"])
            if payload.action in ("detail", "request", "reconcile"):
                _check_receipt(value, station, key if payload.action == "detail" else None)
                if payload.action in ("request", "reconcile"):
                    _assert(value["request_id"] == key)
                if payload.action == "reconcile":
                    _reconcile(station, value)
        return result
    except site.InferenceError as exc:
        raise HTTPException(
            409 if exc.code == "context_stale" else 503, "连接已变化，请回原站点核对任务"
        ) from None
    except (KeyError, TypeError, ValueError, OSError, ImportError, sqlite3.Error, StopIteration):
        raise HTTPException(409, "站点或项目信息已变化，请刷新后核对") from None
