"""Desktop admission for the native Agent and legacy one-shot clients."""
from __future__ import annotations

import asyncio
import os
import re
import time
import uuid
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from fastapi import HTTPException

from ..agent.agent import Agent
from ..agent.agents import BuiltinAgents
from ..protocol.inference import canonical, decode, digest
from ..providers import site
from ..providers.factory import create_site_provider
from ..session.manager import SessionManager
from ..types import Message, ToolCall, ToolResult
from . import desktop_drafts as drafts
from .desktop_permissions import get_mode, request_user_approval
from .state import ServerState
from .workspace_scope import _session_owner_kwargs

REPORT_NAME = re.compile(r"[\w\u4e00-\u9fff][\w \-]{0,95}\.(?:md|txt|csv|tsv)")


def report(calls):
    """A suggestion conveys no approval or authority, including through extra fields."""
    if len(calls) != 1 or calls[0]["function"]["name"] != "write":
        raise site.InferenceError("unsupported_input")
    call, = calls
    args = decode(call["function"]["arguments"])
    if (set(args) != {"filePath", "content"} or not isinstance(args["filePath"], str)
            or not REPORT_NAME.fullmatch(args["filePath"]) or not isinstance(args["content"], str)
            or "\x00" in args["content"] or not args["content"].strip() or len(args["content"]) > 32000):
        raise site.InferenceError("unsupported_input")
    return ToolCall("write", call["id"], args)


async def append(plan, message, *, initial=False):
    def save(session):
        if initial and session.current_revision != plan.approval.revision:
            raise site.InferenceError("context_stale")
        session.messages.append(message)
        session.last_active_at = time.time()
        if initial and (not session.title or (getattr(plan, "side_parent", "") and session.title == "侧边聊天")):
            session.title = ("侧边聊天 · " if getattr(plan, "side_parent", "") else "") + plan.approval.selection.text[:60]
        return session

    result = await SessionManager.mutate(plan.sid, save, **_session_owner_kwargs(plan.owner, include_workspace=True))
    if not result:
        raise site.InferenceError("context_stale")
    # The ordinary Agent may still be cached from a previous local turn. Never
    # install the single-use provider into that cache or inherit its tool state.
    if plan.sid in ServerState.sessions:
        ServerState.sessions[plan.sid]["messages"] = list(result.messages)
    cached = ServerState.agents.get(plan.sid)
    if cached:
        cached.messages = list(result.messages)
    return result


async def _act(plan, session, request, agent, call, send, *, execute=None):
    name, content = call.arguments["filePath"], call.arguments["content"]
    path = Path(session.workdir) / name
    if (request.get("agent_name") not in (None, "", "build") or session.metadata.get("plan_mode")
            or not plan.approval.selection.reports or not plan.target["tools"] or os.path.lexists(path)):
        raise site.InferenceError("permission_denied")
    await site.call("check", target=plan.target)
    signature = digest([plan.sid, plan.approval.rid, call.call_id, call.tool_name, call.arguments])
    await plan.advance("dispatch", "confirming", action=signature)
    # Only the permission pinned by the local preview can skip a prompt. A
    # later upgrade never authorizes an earlier request, and revocation wins.
    unattended = plan.approval.full_access and get_mode(session) == "full"
    if not unattended:
        answer = await request_user_approval(plan.sid, "write", {
            "site_suggestion": True, "origin": plan.target["origin"],
            "model": (plan.target.get("catalog") or {}).get("label") or plan.target["name"],
            "workspace": plan.owner.workspace_id, **call.arguments,
        }, send=send)
        if answer != "once":
            await plan.advance("confirming", "refused", reason="permission_denied")
            return "已拒绝模型建议，本机没有写入文件。", "refused"

    await site.call("check", target=plan.target)
    if ServerState.session_cancelled(plan.sid):
        raise asyncio.CancelledError
    # Constrain, never relax, the existing local permission and sandbox policy.
    agent._exclusive_report = (name, content)

    async def only_this_write(tool, arguments):
        if tool == "write" and arguments == call.arguments:
            return "once"
        return "reject"

    agent.set_permission_handler(only_this_write)
    await plan.advance("confirming", "executing")
    if unattended and get_mode(session) != "full":
        await plan.advance("executing", "failed", reason="permission_denied")
        return "本机权限已调整，未写入文件。", "failed"
    result = await (execute or agent._execute_tool)(call)
    if result.error:
        await plan.advance("executing", "failed", reason="write_failed")
        return "本机未能完成写入，请核对权限和目标文件。不会自动重试。", "failed"
    await plan.advance("executing", "executed")
    return f"已在本机工作区新建报告 \u0060{name}\u0060。文件和工具结果留在本机。", "executed"


async def agent_response(plan, session, request, user, body, delta, send):
    from .desktop_inference import current_choice
    from .remote_agent import RemoteAgent

    async def guard():
        if ServerState.session_cancelled(plan.sid):
            raise asyncio.CancelledError
        if (await current_choice(plan.owner, plan.sid) != (plan.approval.epoch, plan.target)
                or plan.approval.full_access != (get_mode(session) == "full")):
            raise site.InferenceError("context_stale")

    async def progress(text):
        await send({"type": "status", "status": "thinking", "session_id": plan.sid, "content": text})

    async def write(agent, call, execute):
        checked = report([dict(id=call.call_id, function=dict(name=call.tool_name,
                         arguments=canonical(call.arguments).decode()))])
        _, state = await _act(plan, session, request, agent, checked, send, execute=execute)
        if state != "executed":
            raise site.InferenceError("permission_denied" if state == "refused" else "write_failed")
        await plan.advance("executed", "dispatch")
        return ToolResult("生成报告", "已在本机新建报告。")

    agent = RemoteAgent(session, user, plan.target, body, guard=guard, delta=delta, progress=progress,
                        write=write, on_step=plan.record_step)
    return await agent.respond(), agent.used_sources


async def run_side(plan, message_id, snapshot):
    """Reuse admission, receipts, streaming and cancellation. Only translate events for the side tab."""
    sid = plan.sid
    outcome = {"status": "failed", "session_id": sid}

    async def emit(event):
        if event["type"] == "session":
            session = await SessionManager.get(sid, **_session_owner_kwargs(plan.owner, include_workspace=True))
            if session:
                await ServerState.send_session_event(sid, snapshot(session))
        elif event["type"] == "message":
            field = "content" if event["done"] else "delta"
            await ServerState.send_session_event(sid, {
                "kind": "model_output", "message_id": event["message_id"], field: event[field],
            })
            if event["done"]:
                outcome["status"] = "completed"
        elif event["type"] == "error":
            outcome["error"] = event["error"]
            if event.get("code") == "cancelled":
                outcome["status"] = "cancelled"

    await run(plan, message_id, {}, SimpleNamespace(send_json=emit), SimpleNamespace(adapter=None))
    return outcome


async def run(plan, message_id, request, websocket, transport):
    p, sid = plan.approval, plan.sid
    aid = str(uuid.uuid4())
    common = dict(type="message", message_id=aid, role="assistant", session_id=sid, parent_id=message_id)
    send = websocket.send_json
    accepted = dispatched = False

    async def delta(text):
        await send({**common, "delta": text, "content": text, "done": False})

    try:
        body = await plan.rebuild(initial=True)
        signature = digest(body.model_dump(exclude_none=True))
        await plan.reserve(message_id, signature)
        user = Message("user", p.message, id=message_id, metadata={"inference_id": p.rid})
        session = await append(plan, user, initial=True)
        accepted = True
        await send({"type": "session", "session_id": sid, "user_message_id": message_id,
                    "agent_name": "build", "workdir": session.workdir, "workdir_name": plan.owner.workspace_id,
                    **_session_owner_kwargs(plan.owner, include_workspace=True)})
        await send({"type": "status", "status": "thinking", "session_id": sid, "content": "正在请求所选站点"})
        if not p.selection.agent:
            grant = await site.call("authorize", rid=p.rid, target=plan.target, signature=signature)
            if grant.get("prior"):
                raise site.InferenceError("duplicate")
        if ServerState.session_cancelled(plan.sid):
            raise asyncio.CancelledError
        body = await plan.rebuild()
        await plan.advance("accepted", "dispatch")
        dispatched = True
        from .remote_agent import assistant_context
        state, usage = "completed", {}
        used_sources = False
        if p.selection.agent:
            text, used_sources = await agent_response(plan, session, request, user, body, delta, send)
        else:
            provider = create_site_provider(plan.target, body, signature)
            info = BuiltinAgents.get("build")
            agent = Agent(replace(info, tool_scopes=(*info.tool_scopes, ("write",))), provider,
                          sid, session.workdir, existing_session=session)
            agent._active_client_request_id = p.request_id
            agent._engine._active_guidance_turn_id = f"turn-{message_id}"
            result = await agent._prompt_builder._provider_chat(
                messages=[m.chat_message() for m in body.messages],
                tools=[t.definition() for t in body.tools], on_delta=delta)
            if not plan.target.get("catalog"):
                await site.call("check", target=plan.target)
            text, usage = result.content, result.usage
            if result.tool_calls:
                text, state = await _act(plan, session, request, agent, report(result.tool_calls), send)
        assistant = Message("assistant", text, id=aid, parent_id=message_id, finish="stop",
                            metadata={"inference_id": p.rid, "native_chat_request_id": p.request_id,
                                      **assistant_context(plan.target, body, p.selection, used_sources=used_sources)})
        await append(plan, assistant)
        if state == "completed":
            await plan.advance("dispatch", state)
        final = {**common, "content": text, "done": True, "usage": usage}
        await send(final)
        if transport.adapter:
            await transport.adapter.finish_run(final)
    except (Exception, asyncio.CancelledError) as exc:
        error = (exc if isinstance(exc, site.InferenceError) else site.InferenceError(
            "cancelled" if isinstance(exc, asyncio.CancelledError) else
            "state_lock_busy" if isinstance(exc, HTTPException) and exc.detail == "state_lock_busy" else
            "context_stale" if isinstance(exc, HTTPException) and not dispatched else "outcome_unknown"))
        if not accepted:
            # The trigger, not transport progress, decides whether the draft
            # can actually be released if the disk outcome is ambiguous.
            with suppress(Exception):
                await asyncio.to_thread(drafts.refuse_before_run, plan.owner, plan.side_parent or sid, p.request_id, message_id)
        else:
            for before in ("accepted", "dispatch", "confirming"):
                try:
                    state = {"cancelled": "cancelled", "outcome_unknown": "unknown"}.get(error.code, "failed")
                    await plan.advance(before, state, reason=error.code)
                    break
                except HTTPException as update_error:
                    if update_error.detail == "state_lock_busy":
                        break
        await send({"type": "error", "error": str(error), "code": error.code, "done": True,
                    "session_id": sid, "request_id": p.request_id})
