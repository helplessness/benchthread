"""Deliver sealed Job Protocol facts into their original Web conversation.

The dispatcher's event log is the only cursor. A restart can replay it safely:
the card, notification and continuation receipt share one session transaction.
Opening a board, reading history or reconnecting never starts this work.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import sqlite3
from pathlib import PurePosixPath

from fastapi import HTTPException

from ...protocol.inference import digest
from ...maintenance.runtime import current
from ...runtime.async_completion import record_completion_event
from ...runtime.async_watcher import _build_continuation_payload, append_continuation
from ...session.manager import SessionManager
from ...types import ToolState
from .. import site_files, site_history, site_identity, site_policy
from ..session_lifecycle import _SESSION_DELETE_PENDING
from ..state import ServerState
from .catalog import Catalog, Rejected, require
from .sessions import queue_outcome
from .station import checked_json_result, file_access, invoke, ownership, registered_output, reviewed_result
from .storage import TERMINAL, find

log = logging.getLogger(__name__)
_SUBMIT = "mcp_job-protocol-mcp_submit_job"


def is_station_resume(request):
    """Admit just the original job, never an arbitrary message or new input."""
    from ...runtime.async_completion import async_continuation_identifier
    text = str(request.get("message") or "").strip()
    key = async_continuation_identifier(text)
    return bool(re.fullmatch(r"exec-[0-9a-f]{32}", key)
                and re.fullmatch(r"继续异步任务[ \t]+" + key + r"[。. ]?", text)
                and request.get("async_continuation_id", key) == key
                and not any(request.get(k) for k in ("selected_skills", "site_attachments", "site_task_proof",
                                                       "saved_draft_revision", "desktop_draft", "site_turn")))


def _origin(session, key):
    """Resolve the actual accepted tool call, never an ID pasted into a message."""
    messages = SessionManager.visible_messages(session)
    for message in reversed(messages):
        if message.role != "assistant":
            continue
        for call in message.tool_calls or []:
            info = call.metadata or {}
            if (call.tool_name == _SUBMIT and call.state == ToolState.COMPLETED and not call.error
                    and info.get("accepted_async") is True and info.get("execution_id") == key):
                parent = info.get("origin_turn_id") or message.parent_id
                return next((m for m in messages if m.role == "user" and m.id == parent), None)
    return None


def _linked(session, scope, link):
    return (session and (session.id, session.workspace_id) == (link["session_id"], link["workspace_id"])
            and (session.metadata.get("private_site"), session.tenant_id, session.user_id) == scope
            and session.metadata.get("workspace_generation") == link["generation"]
            and session.id not in _SESSION_DELETE_PENDING and site_history.private(session))


def _handled(session, key):
    mid = "msg-async-continuation-" + key
    return (mid in session.metadata.get("edited_out_message_ids", ())
            or any(e.get("identifier") == key for e in session.metadata.get("async_completion_events", []))
            or any(m.id == mid for m in (*session.messages, *session.display_messages)))


def _final(row):
    return (row["protected"] and row["execution_state"] in TERMINAL
            and row["queue_state"] == "done" and row["check_state"] == "known"
            and row["publication_state"] != "pending")


def _receipt(row, spec, actor=None):
    if row["execution_state"] != "succeeded":
        return None
    require(row["result_ref"] is not None, 409)
    data = json.loads(row["result_ref"])
    if spec["request"]["output_contract"] != "artifact-bundle-v1":
        return checked_json_result(row, spec, data, actor)
    require(row["publication_state"] == "published", 409)
    receipt = site_files.inspect_output(actor, spec["grant"], data["publication"],
                                        task_owner=ownership(row)[1:])
    require(digest(registered_output(receipt)) == digest(data), 409)
    return receipt


def _member_index(files, name):
    # A bare name is safe only if unique across the entire sealed bundle.
    matches = [i for i, item in enumerate(files)
               if (item["relative_path"] if "/" in name else PurePosixPath(item["relative_path"]).name) == name]
    require(len(matches) <= 1, 409, "ambiguous_member")
    return matches[0] if matches else None


def _continuation(row, spec, receipt):
    key, target = row["execution_id"], spec["target"]
    status = {"succeeded": "completed"}.get(row["execution_state"], row["execution_state"])
    issue = dict(title=target["label"], state=status)
    if status == "failed":
        issue["error_summary"] = {
            "expired_before_send": "排队超时，未执行。可以等其他任务完成后再提交。",
            "invalid_arguments": "参数未通过校验，未执行。请核对输入内容及参数组合。",
            "file_grant_unavailable": "未能取得本站文件授权，任务未执行。请核对站点连接和文件权限。",
        }.get(queue_outcome(row).get("reason_code"), "本站未能完成这次计算，请在任务详情中查看执行记录。")
    elif status == "completed":
        if spec["request"]["output_contract"] == "artifact-bundle-v1":
            files = receipt["manifest"]["files"]
            names = "、".join(f["relative_path"][:80] for f in files[:5])
            suffix = " 等" if len(files) > 5 else ""
            issue["result_summary"] = f"本站已保存 {len(files)} 个结果文件（{names}{suffix}）。"
        else:
            issue["result_summary"] = json.dumps(receipt, ensure_ascii=False, separators=(",", ":"))
    return _build_continuation_payload(
        identifier=key, reg=dict(session_id=spec["session"]["session_id"],
                                  target_server=target.get("server", row["target_id"]), target_tool=target["tool"]),
        issue=issue, result_output="",
        station_receipt=dict(job_id=key, status=status, validated=status == "completed"),
    )


def _read_for_analysis(actor, row, spec, receipt):
    """Bounded, verified site reads only on an explicit continuation. Never stage files locally."""
    if spec["request"]["output_contract"] != "artifact-bundle-v1":
        return {"data": receipt}
    access = file_access(ownership(row), actor=actor, expected=spec["grant"])
    files = receipt["manifest"]["files"]
    result = {"total": len(files), "members": []}
    budget = 24 * 1024
    for index, member in enumerate(files[:32]):
        name = PurePosixPath(member["relative_path"])
        summary = {"name": member["relative_path"][:160], "bytes": member["size"]}
        result["members"].append(summary)
        if name.suffix.lower() not in {".txt", ".json", ".log", ".csv", ".tsv", ".md"}:
            continue
        if not 0 < member["size"] <= budget:
            continue
        data = invoke(access, "read", ref=receipt["ref"], index=index, offset=0)
        require(len(data) == member["size"] and hashlib.sha256(data).hexdigest() == member["sha256"], 409)
        budget -= len(data)
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            continue
        if text.isprintable() or all(c.isprintable() or c in "\r\n\t" for c in text):
            summary["text"] = text
    return result


def _job(session, actor, key):
    """One authorization path for a reply, a result viewer and an explicit continuation."""
    service = getattr(current(), "compute", None)
    require(actor and service and service.enabled and not service.paused, 403)
    with service.store.open() as db:
        row = service.read(db, actor, key)
    spec = json.loads(row["approved_spec_ref"])
    link = spec.get("session")
    require(row["request_id"].startswith("chat-") and link and not spec.get("client_id")
            and _linked(session, ownership(row), link), 409)
    origin = _origin(session, key)
    require(origin, 409)
    return service, row, spec, origin


def completed_job(session, actor, key):
    service, row, spec, origin = _job(session, actor, key)
    require(_final(row) and row["execution_state"] == "succeeded"
            and reviewed_result(service.owner, row), 409)
    return row, spec, _receipt(row, spec, actor), origin


def _view_binding(session, actor, key):
    """Validate history, the signed-off mapping and the original versions on every read."""
    from .chat import selected_files
    from .gateway import payload

    row, spec, receipt, origin = completed_job(session, actor, key)
    require(spec["request"]["output_contract"] == "artifact-bundle-v1" and row["downstream_ref"], 409)
    service = current().compute
    target = service.check(row, spec, read_publication=True)
    gateway = service.gateway
    ref = gateway.reference(row, spec)
    require(ref == json.loads(row["downstream_ref"]), 409)
    job = gateway.lookup_submission(ref)
    require(job and job["status"] == "succeeded" and job["send_phase"] == "ack" and job["remote_id"], 409)
    selected_files(actor, [item["ref"] for item in spec["request"]["inputs"]])
    return (gateway, target, payload(row, spec)["call_context"], job["remote_id"], receipt["ref"],
            origin.id, row["revision"])


async def view_result(session, actor, request):
    """Read outside the site mutation lock: the MCP can itself verify its publication here."""
    key = request.identifier
    require(re.fullmatch(r"exec-[0-9a-f]{32}", key) and not (request.probe and request.call), 400)
    binding = await asyncio.to_thread(_view_binding, session, actor, key)
    gateway, target, context, remote, bundle = binding[:5]
    result = await gateway.view_result(target, context, remote, bundle, request)
    # A session may have been deleted, edited, or accessed under a revoked login while waiting.
    latest = await SessionManager.get(session.id, tenant_id=session.tenant_id, user_id=session.user_id,
                                      workspace_id=session.workspace_id)
    require(latest, 404)
    checked = await asyncio.to_thread(_view_binding, latest, actor, key)
    require(checked[0] is gateway and checked[2:] == binding[2:], 409)
    return result


def _direct_attachment(actor, matches, name):
    from .chat import selected_files

    require(all(ref == matches[0] for ref in matches), 409, "ambiguous_member")
    info, = selected_files(actor, [matches[0]]).values()
    index = _member_index(info["manifest"]["files"], name)
    require(index is not None, 409)
    return dict(ref=info["ref"], member=index, direct=True)


def attachment(session, actor, message_id, name):
    """Resolve exact versions in visible messages, including pre-index job receipts."""
    from .. import site_turns
    from ...protocol.compute import input_fact
    from .chat import selected_files

    messages = SessionManager.visible_messages(session)
    message = next((m for m in messages if m.id == message_id), None)
    if not message or message.role not in ("assistant", "user"):
        raise HTTPException(404, "这条消息已不可用")
    parent = message.id if message.role == "user" else message.parent_id
    user = next((m for m in messages if m.role == "user" and m.id == parent), None)
    if not user:
        return None
    try:
        refs = site_turns.attachments(session, user.id)
        earlier = []
        if message.role == "assistant" and name.endswith(".pdf") and "/" not in name:
            # The current turn takes precedence. Never bind a link to a later
            # download, a hidden turn or an arbitrary name in personal storage.
            matches, parents = [], set()
            for m in messages:
                if m.role == "user":
                    parents.add(m.id)
                elif m.role == "assistant" and m.parent_id in parents:
                    for call in m.tool_calls or []:
                        item = (call.metadata or {}).get("site_direct_files")
                        if (call.state == ToolState.COMPLETED and isinstance(item, dict)
                                and name in item.get("names", [])):
                            (matches if m.parent_id == user.id else earlier).append(item["ref"])
                if m.id == message.id:
                    break
            if matches:
                require(name not in refs, 409, "ambiguous_member")
                return _direct_attachment(actor, matches, name)
        if name in refs:
            info = selected_files(actor, [refs[name]]).get(name)
            require(info, 409)
            return dict(ref=info["ref"], member=0)

        # A continuation refers to its original submission. Never search the personal
        # space by name, even if the old version was deleted and the name reused.
        resume = (user.metadata or {}).get("async_completion_receipt") or {}
        key = resume.get("identifier")
        if not key:
            key = next((call.metadata["execution_id"] for m in messages
                        if m.role == "assistant" and m.parent_id == user.id
                        for call in (m.tool_calls or []) if call.tool_name == _SUBMIT
                        and (call.metadata or {}).get("accepted_async") is True
                        and call.metadata.get("execution_id")), None)
        if key:
            _, row, spec, origin = _job(session, actor, key)
            require(origin.id == user.id or resume.get("identifier") == key, 409)
            inputs = spec["request"]["inputs"]
            if not refs and inputs:
                by_name = selected_files(actor, [i["ref"] for i in inputs])
                if name in by_name:
                    info = by_name[name]
                    require(any(input_fact(i["pointer"], info) == i for i in inputs), 409)
                    return dict(ref=info["ref"], member=0)
            if (_final(row) and row["execution_state"] == "succeeded"
                    and spec["request"]["output_contract"] == "artifact-bundle-v1"):
                result = _receipt(row, spec, actor)
                index = _member_index(result["manifest"]["files"], name)
                if index is not None:
                    return dict(ref=result["ref"], member=index, execution=key)
        # Old turns without a provable version may never fall back to an unrelated
        # workspace file merely because the personal attachment had the same name.
        if '本站附件（文件名）' in user.content and json.dumps(name, ensure_ascii=False) in user.content:
            raise Rejected(409, "unverified_attachment")
        if earlier and not key and name in (message.content or ""):
            return _direct_attachment(actor, earlier, name)
        return None
    except (Rejected, HTTPException, ValueError, KeyError, TypeError, OSError, sqlite3.Error) as exc:
        if isinstance(exc, Rejected) and exc.code == "ambiguous_member":
            raise HTTPException(409, "ambiguous_member") from None
        raise HTTPException(409, "无法核对这条消息中的文件版本，请从本站文件重新选择。") from None


def restore(session, event, actor):
    """Re-authorize the immutable result, including its file grant, before every model request."""
    key = event.get("identifier")

    def check():
        require(key == event.get("job_id"), 403)
        row, spec, receipt, origin = completed_job(session, actor, key)
        require(spec["target"].get("server", row["target_id"]) == event["target_server"]
                and spec["target"]["tool"] == event["target_tool"]
                and event.get("origin_turn_id") == origin.id, 409)
        return row, spec, receipt, origin

    def recheck():
        try:
            return check()
        except (Rejected, HTTPException, ValueError, KeyError, TypeError, OSError, sqlite3.Error) as exc:
            raise ValueError("当前会话无法读取原任务结果，请检查账号权限和结果文件。") from exc

    row, spec, receipt, origin = recheck()
    try:
        result = _read_for_analysis(actor, row, spec, receipt)
    except (Rejected, HTTPException, OSError, sqlite3.Error) as exc:
        raise ValueError("暂时无法核对本站结果，请稍后再试。") from exc
    return origin, result, recheck


class _Busy(Exception):
    """A foreground write owns the transcript. Recheck the original turn later."""


def _busy(sid):
    return bool(ServerState.get_turn_task(sid) or ServerState.get_guidance_task(sid) or ServerState.is_running(sid))


def _delivery_context(service, key):
    with service.store.open() as db:
        row = find(db, key)
        if (not row or not row["request_id"].startswith("chat-")
                or row["review_cycle"] != service.owner.state["cycle"]):
            return
        # The terminal event is visible one commit before Store._confirm.
        # Its rowid won't advance again. Keep this key in the notifier's
        # backoff list without blocking later notices or reading unsealed data.
        require(row["protected"], 503, "protection_pending")
        if not _final(row):
            return
        spec = json.loads(row["approved_spec_ref"])
        link = spec.get("session")
        if not link or spec.get("client_id"):
            return
        service.store.verify(db, key, observing=True)
    scope = ownership(row)
    service.can_read(row, scope, Catalog())
    epoch = site_policy.authority(*scope[1:])
    require(epoch, 403)
    return row, spec, link, scope, epoch


async def deliver(service, key):
    context = await asyncio.to_thread(_delivery_context, service, key)
    if not context:
        return
    row, spec, link, scope, epoch = context
    token = site_identity.job_owner.set((*scope[1:], epoch))
    try:
        await _deliver_owned(service, row, spec, link, scope)
    finally:
        site_identity.job_owner.reset(token)


async def _deliver_owned(service, row, spec, link, scope):
    key = row["execution_id"]
    sid = link["session_id"]
    owner = dict(tenant_id=scope[1], user_id=scope[2], workspace_id=link["workspace_id"])
    session = await SessionManager.get(sid, **owner)
    if not _linked(session, scope, link) or _handled(session, key):
        return
    if _busy(sid):
        raise _Busy
    origin = _origin(session, key)
    if not origin:
        return
    receipt = await asyncio.to_thread(_receipt, row, spec)
    continuation = _continuation(row, spec, receipt)

    def attach(live):
        # No await between the final subject, generation and original turn checks
        # and writing the card. An edit/delete must never recreate a message.
        service.writable()
        service.can_read(row, scope, Catalog())
        if _busy(sid):
            raise _Busy
        require(_linked(live, scope, link) and not _handled(live, key)
                and getattr(_origin(live, key), "id", None) == origin.id, 409)
        state = append_continuation(live, continuation)
        if state == "queued":
            raise _Busy
        require(state == "delivered", 409)
        return state

    await record_completion_event(session_id=sid, identifier=key, job_id=key, continuation=continuation,
                                  origin_turn_id=origin.id, owner=owner, deliver=attach)


def _page(service, after):
    # No second queue or checkpoint database. Only the current revision of
    # a finished request can be delivered, including cancellations before start.
    with service.store.open() as db:
        return list(db.execute("""
            SELECT e.rowid,e.execution_id FROM station_event e
            JOIN station_request r ON r.execution_id=e.execution_id AND r.revision=e.revision
            JOIN dispatch_attempt d ON d.execution_id=e.execution_id
            WHERE e.rowid>? AND r.request_id LIKE 'chat-%' AND d.queue_state='done'
            ORDER BY e.rowid LIMIT 32""", (after,)))


async def notify_sessions(service):
    after = 0
    retry = {}
    clock = asyncio.get_running_loop().time
    while service.enabled:
        try:
            if not service.paused:
                page = await asyncio.to_thread(_page, service, after)
                # Preserve completion order when catching up several jobs in one chat.
                # A bad receipt must not keep the whole page from progressing.
                pending = [key for key, (due, _) in retry.items() if due <= clock()][:32]
                pending.extend(key for _, key in page)
                for key in dict.fromkeys(pending):
                    _, delay = retry.pop(key, (0, 1))
                    try:
                        await deliver(service, key)
                        continue
                    except _Busy:
                        delay = 1
                    except (HTTPException, Rejected) as exc:
                        status = exc.status_code if isinstance(exc, HTTPException) else exc.status
                        if status < 500 and status not in (408, 429):
                            continue
                    except Exception as exc:
                        log.warning("Station notice deferred for %s (%s)", key, type(exc).__name__)
                    delay = min(delay * 2, 60)
                    retry[key] = (clock() + delay, delay)
                if page:
                    after = page[-1][0]
        except Exception as exc:
            log.warning("Station notice scan deferred (%s)", type(exc).__name__)
        await asyncio.sleep(2)
