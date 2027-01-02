"""Local references to site work. No site messages, credentials or results in local history."""

from __future__ import annotations

import asyncio
import hmac
import sqlite3
from contextlib import closing

from fastapi import HTTPException

from .. import desktop_scope
from ..maintenance.runtime import current
from ..protocol.compute import receipt_key
from ..protocol.inference import digest
from ..providers import site
from ..runtime import async_resume
from ..session.manager import SessionManager
from ..sqlite_runtime import connect as sqlite_connect
from . import desktop_drafts, desktop_files, project_roots, workdirs
from .desktop_files import Project, Source, _assert
from .workspace_scope import _session_owner_kwargs

ACTIVE = "state IN ('pending','accepted') AND local_task_ref IS NOT NULL"


def session_stamp(owner, generation, sid, created_at):
    return digest([owner.tenant_id, owner.user_id, owner.workspace_id, generation, sid, str(created_at)])


def stamp(project, sid):
    try:
        desktop_scope.session_record(
            sid, directory=str(project.directory), workspace_id=project.owner.workspace_id
        )
        path = desktop_scope.checked(current().root / ".tcode/sessions.sqlite")
        with closing(sqlite_connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("SELECT created_at FROM sessions WHERE id=?", (sid,)).fetchone()
        _assert(row)
        return session_stamp(project.owner, project.generation, sid, row[0])
    except desktop_scope.Unavailable:
        raise HTTPException(409, "原会话已更改，请重新选择") from None


def _links(where, *params):
    path = desktop_scope.checked(workdirs.workspace_state_db_path(str(current().root)))
    if not path.is_file():
        return []
    with closing(sqlite_connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        if "local_task_ref" not in {r[1] for r in db.execute("PRAGMA table_info(desktop_compute_refs)")}:
            return []
        return [
            dict(r)
            for r in db.execute(
                f"SELECT * FROM desktop_compute_refs WHERE {ACTIVE} AND {where} ORDER BY rowid DESC", params
            )
        ]


def _link(ref):
    rows = _links("local_task_ref=?", ref)
    _assert(len(rows) == 1, "任务关联已失效")
    return rows[0]


def _source(user, row):
    owner = workdirs.WorkspaceContext(user.tenant_id, user.user_id, row["workspace_id"])
    project = Project.get(owner)
    _assert(
        row["session_id"]
        and row["generation"] == project.generation
        and stamp(project, row["session_id"]) == row["session_stamp"],
        "原会话不可用",
    )
    return project


def _target(station):
    return Source(site=station["site"], binding=station["binding"])


def list_for_session(user, cmd, stations):
    """Local index only. No request to a station and no reconciliation on a list read."""
    from .desktop_compute import _scope

    _assert(cmd.workspace_id and cmd.session_id)
    rows = _links("workspace_id=? AND session_id=?", cmd.workspace_id, cmd.session_id)
    if not rows:
        return {"links": []}
    project = Project.get(workdirs.WorkspaceContext(user.tenant_id, user.user_id, cmd.workspace_id))
    source = stamp(project, cmd.session_id)
    links = []
    for row in rows:
        if row["generation"] != project.generation or row["session_stamp"] != source:
            continue
        matches = [s for s in stations if _scope(s) == row["subject"]]
        links.append(
            {
                "reference": row["local_task_ref"],
                "target": _target(matches[0]).model_dump() if len(matches) == 1 else None,
            }
        )
    return {"links": links}


def overview(user, stations):
    """Index existing local references without opening a remote file or reconciling a request."""
    from .desktop_compute import _scope

    links = []
    for row in _links("1"):
        try:
            _source(user, row)
        except (HTTPException, desktop_scope.Unavailable, OSError, ValueError):
            continue
        matches = [s for s in stations if _scope(s) == row["subject"]]
        item = dict(reference=row["local_task_ref"], workspace_id=row["workspace_id"],
                    session_id=row["session_id"], created_ms=row["created"] * 1000, target=None)
        if len(matches) == 1:
            item.update(target=_target(matches[0]).model_dump(), execution_id=row["execution_id"],
                        later=bool(row["follow_up"]),
                        receipt=receipt_key(row["request_id"], row["digest"], row["source"],
                                            row["target_id"], row["target_version"], row["contract_digest"]))
        links.append(item)
    return {"links": links}


def _message(ref):
    return "msg-site-request-" + ref


def _match(row, station, job):
    from .desktop_compute import _check_receipt, _scope

    _check_receipt(job, station, row["execution_id"])
    _assert(
        _scope(station) == row["subject"]
        and job.get("source") == "desktop"
        and all(
            job.get(k) == row[field]
            for k, field in (
                ("request_id", "request_id"),
                ("request_digest", "digest"),
                ("origin_ref", "source"),
                ("target_id", "target_id"),
                ("target_version", "target_version"),
                ("contract_digest", "contract_digest"),
            )
        ),
        "请回原站点核对这条任务",
    )


async def _read(project, row, station, *, recover=False):
    from .desktop_compute import _call, _reconcile

    result = await _call(_target(station), row["request_id"])
    _assert(result["status"] == 200, "暂时无法确认，请按原号核实")
    job = result["value"]
    _match(row, station, job)
    _assert(_link(row["local_task_ref"]) == row)
    project.validate()
    if row["state"] == "pending" and recover:
        _reconcile(station, job)
        row.update(state="accepted", execution_id=job["execution_id"])
    return job


def _guard(row, station, job, saved):
    # A UI freshness check only. Every action must also re-read the original job.
    return digest(
        [
            row["local_task_ref"],
            station["binding"],
            job["execution_id"],
            job["attempt"],
            job["revision"], job.get("target_tool"),
            (job.get("artifact") or {}).get("manifest_digest"),
            saved,
        ]
    )


async def _result(project, row, station, job, *, verify):
    artifact = job.get("artifact")
    if not (
        job.get("execution_state") == "succeeded"
        and job.get("handoff_state") == "finished"
        and job.get("check_state") == "known"
        and job.get("publication_state") == "published"
        and job.get("result_available") is True
        and isinstance(artifact, dict)
        and artifact.get("verification") == "registered"
        and artifact.get("source") == "site"
        and artifact.get("conclusion") == "unconfirmed"
        and job.get("continuation_ready") is True
    ):
        return None
    # A linked job can be the first request after a cold start. Neither the
    # submit route nor the file panel has necessarily loaded the bundled SDK.
    desktop_files.sdk()
    selected = desktop_files.Action(
        action="open", target=_target(station), workspace_id=row["workspace_id"], ref=artifact["ref"]
    )
    channel = await desktop_files._open(selected)
    selected.channel = channel["binding"]
    info = await desktop_files._info(selected, channel)
    _assert(
        digest(info["manifest"]) == artifact["manifest_digest"]
        and info["count"] == artifact["count"]
        and info["size"] == artifact["size"]
    )
    copies = await asyncio.to_thread(desktop_files._copies, project, info, verify=verify)
    project.validate()
    return sorted(i for i, state in copies.items() if state == "delivered" and 0 <= i < info["count"])


async def resolve(user, cmd, station):
    from .desktop_compute import _scope

    row = _link(cmd.key)
    _assert(row["subject"] == _scope(station))
    project = _source(user, row)
    _assert(cmd.workspace_id == row["workspace_id"] and cmd.session_id == row["session_id"])
    if cmd.action == "unlink":
        _assert(row["state"] == "accepted", "先核实原提交，再解除本机关联")
        with project_roots.database(str(current().root)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            _assert(
                db.execute(
                    """UPDATE desktop_compute_refs SET state='detached'
                WHERE local_task_ref=? AND subject=? AND state='accepted' AND session_stamp=?""",
                    (cmd.key, row["subject"], row["session_stamp"]),
                ).rowcount
                == 1
            )
        return {"detached": True}
    job = await _read(project, row, station, recover=True)
    result = {"reference": cmd.key, "job": job, "later": bool(row["follow_up"])}
    if row["instruction_hash"] and job["execution_state"] == "succeeded":
        status = async_resume.site_claim_state(project.owner, cmd.session_id, cmd.key)
        if status:
            result["continuation"] = status
        else:
            saved = await _result(project, row, station, job, verify=False)
            if saved is not None:
                result.update(
                    saved=len(saved),
                    continuation="ready" if saved or not row["follow_up"] else "save",
                    proof=_guard(row, station, job, saved),
                )
    _assert(_link(cmd.key) == row)
    return result


async def claim(connection, owner, session, ref, request_id, proof):
    """Resolve a local UI request without accepting any remote facts from the renderer."""
    from .desktop_compute import _scope, _sites
    from .session_lifecycle import _SESSION_DELETE_PENDING

    async def authorize():
        row = _link(ref)
        _assert(
            session
            and row["instruction_hash"]
            and row["state"] == "accepted"
            and row["session_id"] == session.id
            and row["workspace_id"] == owner.workspace_id
        )
        project = _source(owner, row)
        _assert(project.owner == owner)
        matches = [s for s in await _sites() if _scope(s) == row["subject"]]
        _assert(len(matches) == 1)
        station = matches[0]
        job = await _read(project, row, station)
        saved = await _result(project, row, station, job, verify=True)
        _assert(saved is not None and (not row["follow_up"] or saved))
        _assert(hmac.compare_digest(_guard(row, station, job, saved), proof))
        # The authenticated receipt includes continuation_ready only after
        # the server checks its live registry, binding, publication and ACL.
        # _match also pins the original target version and contract digest.
        _assert(isinstance(job.get("target_tool"), str) and job["target_tool"])
        target = dict(target_id=row["target_id"], tool=job["target_tool"])
        # Both deletes and edits of the original human instruction revoke continuation.
        source = await SessionManager.get(session.id, **_session_owner_kwargs(owner, include_workspace=True))
        _assert(
            source
            and session.id not in _SESSION_DELETE_PENDING
            and not SessionManager.is_archived_session(source)
        )
        original = next(
            (
                m
                for m in SessionManager.visible_messages(source)
                if m.id == _message(ref) and m.role == "user"
            ),
            None,
        )
        _assert(original and digest(original.content) == row["instruction_hash"])
        _assert(_link(ref) == row and stamp(project, session.id) == row["session_stamp"])
        return original, target, job["artifact"]["count"], len(saved)

    async def recheck():
        try:
            return await authorize()
        except (
            HTTPException,
            OSError,
            RuntimeError,
            ValueError,
            TypeError,
            sqlite3.Error,
            site.InferenceError,
            KeyError,
            ImportError,
        ) as exc:
            raise ValueError("请在原会话核对账号、任务和已保存的文件。") from exc

    try:
        desktop_drafts.trusted_window(connection)
    except HTTPException:
        raise ValueError("请在原桌面窗口继续。") from None
    if not isinstance(proof, str) or not request_id:
        raise ValueError("请先重新打开原任务。")
    original, target, count, saved = await recheck()
    return async_resume.claim_site(
        session, ref, request_id, original=original, recheck=recheck, target=target, count=count, saved=saved
    )
