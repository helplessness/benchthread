"""Read the original desktop records. This is not an account or a desktop-gate login."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
from dataclasses import asdict, replace

from ...maintenance import runtime
from ...message_context import is_real_user_message
from ...research.citations import project_knowledge_citations
from ...runtime.async_completion import compact_job_result, verified_event_receipt
from ...runtime.async_resume import SITE_PREFIX
from ...runtime.telemetry import redact_telemetry_text
from ...session.manager import SessionManager
from .. import session_activity, workdirs
from .._shared import _is_internal_frontend_message
from ..input_limits import COMPOSER_CREDENTIAL, composer_text
from ..session_activity_jobs import Scope, activity_records, job_details
from ..state import ServerState
from .access import Selection, require


def selected(session) -> Selection:
    return Selection(session.workspace_id, (session.metadata or {}).get("workspace_generation"),
                     session.id, session.created_at)


def _workspace_name(selection, row):
    # Only a display label. Device identity always uses the stable workspace and generation.
    if row and row["generation"] == selection.generation:
        label = row.get("list_alias") or row.get("display_name")
        if label:
            return visible_text(session_activity._first_line(label)[:100]) or "本机工作区"
    return "本机工作区" if re.fullmatch(r"ws-[a-f0-9]{24}", selection.workspace) else selection.workspace


def _title(session):
    title = session_activity._first_line(session.title)
    if (not title or title == "New Chat" or
            ((session.metadata or {}).get("edited_out_message_ids") and not session.metadata.get("user_named_session"))):
        return "新会话"
    return visible_text(title[:100]) or "新会话"


# Common desktop roots can contain spaces (for example Application Support).
# Bound the match to the current line and ordinary prose delimiters.
_HOST_PATH = re.compile(
    r"(?<![A-Za-z0-9_:/])(?:file://|[a-z]:[\\/]|\\\\|~?/+(?:Users|Volumes|Applications|Library|"
    r"private|var|opt|home|tmp|etc|workspace)/)[^\n\r`\"'<>，。；！？、|]*", re.I)
_LOCAL_PATH = re.compile(r"(?<![\w:/])(?:file://\S+|[a-z]:[\\/]\S+|\\\\\S+|~?/(?:[\w.-]+/)+\S*)", re.I)


def visible_text(text: str) -> str:
    # Never return rich blocks, arbitrary metadata, local links, raw attachment
    # prompts or reasoning/tool output to a paired device.
    if not isinstance(text, str):
        return ""
    body = composer_text(text)
    if COMPOSER_CREDENTIAL.search(body) or re.search(
        r"(?:密码|密钥|令牌|口令|验证码)\s*(?:是|为|[:：=])|://[^/\s]+@|https?://\S+\?", body, re.I
    ):
        return "这条消息可能含有凭据，请在电脑上查看。"
    body = _HOST_PATH.sub("［电脑路径］", body[:12000])
    return _LOCAL_PATH.sub("［电脑路径］", redact_telemetry_text(body, limit=12000))


def transcript(session, before: str = "", jobs=()):
    removed = set((session.metadata or {}).get("edited_out_message_ids") or ())
    # The archive reader may fill display_messages on a cache miss. Keep
    # that optimization off the live conversation when a phone only reads.
    messages = SessionManager.visible_messages(replace(session))
    if before:
        end = next((i for i, m in enumerate(messages) if m.id == before), -1)
        require(end >= 0, 409, "会话已更新，请重新查看")
        messages = messages[:end]
    result = []
    size = 0
    for msg in reversed(list(project_knowledge_citations(messages))):
        if (not msg.id or msg.id in removed or msg.role not in ("user", "assistant")
                or msg.summary or _is_internal_frontend_message(msg)
                or any((msg.metadata or {}).get(key) for key in (
                    "side_chat_context", "async_hidden_prompt", "superseded_by_guidance",
                    "goal_round_id", "side_chat_relay", "internal", "hidden"))):
            continue
        if not isinstance(msg.content, str):
            continue
        meta = msg.metadata or {}
        guidance = meta.get("guidance") or {}
        # Guidance V2 stores human additions separately from the original
        # request. Keep their labels without revealing the handoff metadata.
        mode = guidance.get("mode") if isinstance(guidance, dict) and guidance.get("id") else ""
        steering = msg.role == "user" and (
            meta.get("phone_action") == "steer" or
            (mode == "steer" and not meta.get("turn_interruption") and not meta.get("side_chat_source")
             and not msg.content.startswith("[COMPACTION MARKER")))
        interrupted = meta.get("turn_interruption") or {}
        stopped = (msg.role == "user" and meta.get("phone_action") in ("send", "queue", "continue")
                   and isinstance(interrupted, dict) and interrupted.get("state") == "interrupted"
                   and interrupted.get("turn_id") == "turn-" + msg.id
                   and is_real_user_message(replace(msg, metadata={**meta, "turn_interruption": None})))
        if msg.role == "user" and (not (is_real_user_message(msg) or steering or stopped)
                                   or msg.content.startswith("Async Symphony issue finished:")):
            continue
        if msg.role == "assistant" and (msg.tool_calls or msg.finish == "tool_calls"):
            continue
        # Native completion messages contain local output paths, opaque
        # registration IDs and raw tool output. Expose only a scoped pointer
        # to an owned job. The phone uses the current result projection.
        prefix = "msg-async-continuation-"
        receipt = msg.role == "assistant" and (
            msg.id.startswith(prefix) or getattr(msg, "presentation", None) == "async_completion")
        task = msg.id.removeprefix(prefix) if receipt else ""
        text = "任务记录已更新" if receipt else visible_text(msg.content)
        if not text:
            continue
        if len(result) >= 50 or size + len(text) > 96_000:
            return list(reversed(result)), True
        size += len(text)
        row = dict(id=msg.id, role=msg.role, text=text, time=msg.created_at)
        if task and task in jobs:
            row["task"] = task
        if stopped:
            row["stopped"] = True
        if steering:
            row["steer"] = True
        elif msg.role == "user" and (meta.get("phone_action") == "queue" or mode == "queue"):
            row["queued"] = True
        result.append(row)
    return list(reversed(result)), False


def _results(session):
    # Fail closed on ambiguous legacy records. The index is local to one read.
    events = {}
    for event in (session.metadata or {}).get("async_completion_events") or ():
        key = event.get("identifier") if isinstance(event, dict) else None
        if isinstance(key, str) and key and not key.startswith(SITE_PREFIX):
            events[key] = event if key not in events else None
    return events


def _summary(event):
    # Only the human presentation or a complete public numeric projection.
    # Never present a raw MCP envelope, attachment list or private job handle.
    for key in ("presentation_summary", "result_summary"):
        raw = event.get(key)
        if not isinstance(raw, str) or not raw.strip():
            continue
        text = raw.strip()
        if text.startswith(("{", "[")):
            try:
                data = json.loads(text)
            except (ValueError, RecursionError):
                continue
            if not isinstance(data, dict):
                continue
            if isinstance(data.get("summary"), str) and data["summary"].strip():
                text = data["summary"].strip()
                if text.startswith(("{", "[")):
                    continue
            elif (all(re.fullmatch(r"[\w .%-]{1,48}", k) and not re.search(
                    r"(?:^|_)(?:id|key|job|token|pin|path|file|secret)(?:_|$)", k, re.I)
                    and (type(v) in (int, float) or
                         (isinstance(v, list) and all(type(n) in (int, float) for n in v)))
                    for k, v in data.items())):
                text = compact_job_result(data)
            else:
                continue
        label = visible_text(text)
        if (label and all(not event.get(k) or str(event[k]) not in label for k in ("job_id", "run_id"))
                and not re.search(r"(?:<redacted>|\[REDACTED\]|凭据，请在电脑上查看)", label, re.I)):
            return label
    return ""


def _version(session, event):
    """Cover the original result, not mutable notification/read flags."""
    if not event:
        return ""
    context = event.get("task_context") or {}
    if (event.get("kind") != "async_completion" or event.get("session_id") != session.id
            or event.get("delivery_status") not in ("delivered", "stored")
            or event.get("continuation_status") != "available" or not event.get("can_continue")
            or not event.get("target_tool") or not event.get("target_server")
            or not isinstance(context, dict) or not Scope.of(session).matches(context)
            or not (context.get("request") or event.get("origin_turn_id")) or not _summary(event)):
        return ""
    body = {k: event.get(k) for k in (
        "id", "session_id", "identifier", "job_id", "run_id", "origin_turn_id", "task_context", "status",
        "target_server", "target_tool", "result_receipt", "result_summary", "presentation_summary",
        "content_blocks", "artifacts",
        "workspace_files", "error_summary", "output_path", "output_abs_path",
    )}
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def result_version(session, key):
    return _version(session, _results(session).get(key))


def confirmed_result(session, jobs, key, events=None):
    event = (_results(session) if events is None else events).get(key)
    if (not event or not Scope.of(session).matches_receipt(event, jobs)
            or jobs[key].get("sync_pending") or jobs[key]["status"] != "completed"):
        return ""
    receipt = event.get("result_receipt")
    if receipt is not None and (not isinstance(receipt, dict)
                                or receipt.get("job_id") not in (None, "", event.get("job_id"))):
        return ""
    if not verified_event_receipt(event):
        return ""
    return _version(session, event)


class DesktopReader:
    """Never create a project, run an agent, fetch a result or claim a receipt."""
    def __init__(self, control, user):
        self.control = control
        self.cycle = control.state["cycle"]
        self.account = dict(tenant_id=user.tenant_id, user_id=user.user_id)

    def available(self):
        return (runtime.current() is self.control and runtime.foreground_allowed()
                and self.control.scope.get("desktop") is not None and self.control.state["cycle"] == self.cycle)

    async def choices(self):
        require(self.available(), 503, "本机工作区暂不可用")
        rows = await SessionManager.list(include_archived=False, **self.account)
        states = await asyncio.to_thread(workdirs.list_workspace_states, ServerState.get_workdir(),
                                         statuses={"active"}, **self.account)
        labels = {row["workspace_id"]: row for row in states}
        allowed = await session_activity._visible([s for s in rows if not s.parent_id], self.account)
        items = []
        for s in sorted(allowed.values(), key=lambda s: s.last_active_at, reverse=True):
            selection = selected(s)
            if not selection.generation or (s.metadata or {}).get("private_site"):
                continue
            items.append({**asdict(selection), "title": _title(s),
                          "workspace_name": _workspace_name(selection, labels.get(selection.workspace))})
        return items

    async def resolve(self, selection: Selection):
        require(self.available(), 503, "本机工作区暂不可用")
        session = await SessionManager.get(selection.session, workspace_id=selection.workspace, **self.account)
        require(session and not session.parent_id and selection.generation
                and not (session.metadata or {}).get("private_site")
                and (await session_activity._visible([session], self.account)).get(session.id) is session
                and selected(session) == selection, 410, "原会话已不可用，请在电脑上重新选择")
        require(self.available(), 503)
        return session

    async def check_result(self, action):
        session = await self.resolve(action.device.selection)
        _, jobs, incomplete = await asyncio.to_thread(activity_records, {session.id: Scope.of(session)})
        version = await asyncio.to_thread(confirmed_result, session, jobs[session.id], action.task)
        require(session.id not in incomplete and version == action.version
                and result_version(session, action.task) == action.version,
                409, "任务结果已变化或已处理，请核对原任务")
        return _summary(_results(session)[action.task])

    async def snapshot(self, selection: Selection, *, before: str = "", continuations=False, agent_device=None):
        s = await self.resolve(selection)
        revision = s.current_revision
        scopes = {s.id: Scope.of(s)}
        _, jobs, incomplete = await asyncio.to_thread(activity_records, scopes)
        active = ServerState.is_running(s.id)
        view = session_activity._current_view(s, jobs[s.id], active)
        context = workdirs.WorkspaceContext(workspace_id=selection.workspace, **self.account)
        (messages, older), state = await asyncio.gather(
            asyncio.to_thread(transcript, view, before, jobs[s.id]),
            asyncio.to_thread(workdirs.workspace_state, ServerState.get_workdir(), context),
        )
        records = sorted(jobs[s.id].values(), key=lambda item: item.get("updated_at") or 0, reverse=True)
        # Do not pass tool arguments, provenance, files or the provider's private job id.
        tasks = list(job_details(records, (view.metadata or {}).get("async_completion_events") or ()))
        if continuations and s.id not in incomplete and not before:
            def available():
                events = _results(s)
                for task in tasks:
                    if task.get("continuation_status") == "available":
                        if version := confirmed_result(s, jobs[s.id], task["identifier"], events):
                            task["version"] = version
                            summary = _summary(events[task["identifier"]])
                            if not summary.startswith("{") and len(summary) <= 450:
                                task["summary"] = summary
            await asyncio.to_thread(available)
        require(await self.resolve(selection) is s and s.current_revision == revision, 409, "会话已更新")
        if agent_device and not before and s.id not in incomplete:
            from .tasks import detail
            detail(s, jobs[s.id], agent_device, {"tasks": tasks})
        return dict(session=s.id, workspace=s.workspace_id,
                    workspace_name=_workspace_name(selection, state), title=_title(s),
                    revision=revision, messages=messages, older=older,
                    active=active, tasks=tasks, incomplete=s.id in incomplete)
