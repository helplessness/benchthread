"""Receipts on the original desktop editor and Guidance stores.

No phone command log, device-specific queue or plaintext draft copy. The device
and grant are part of the authorization check, *not* a new idempotency key.
"""
from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import uuid
from dataclasses import dataclass

from fastapi import HTTPException

from ...file_lock import StateLockBusy
from ...runtime.guidance_store import PHONE_FOREGROUND
from .. import desktop_drafts as drafts
from ..input_limits import ChatInputLimitError, allows_inline_suggestion, validate_chat_message
from ..workdirs import WorkspaceContext
from .access import Device, require
from .workspace import visible_text

_FIELDS = {
    "send": {"revision", "message"}, "steer": {"reply", "message"},
    "queue": {"reply", "message"}, "stop": {"reply"},
    "continue": {"revision", "task", "version"}, "receipt": set(),
}
_ID = re.compile(r"[0-9a-f]{32}")
_CONFLICT = "操作编号或授权已变化，请核对原会话"


@dataclass(frozen=True)
class Action:
    owner: WorkspaceContext
    device: Device
    kind: str
    request: str
    signature: str
    text: str = ""
    revision: int = -1
    reply: str = ""
    task: str = ""
    version: str = ""
    files: str = ""
    model_choice: str = ""

    @classmethod
    def parse(cls, reader, device, kind, data):
        require(kind in _FIELDS, 404, "此操作未开放")
        require(device.access in ("chat", "continue", "agent") and
                (kind != "continue" or device.access in ("continue", "agent")),
                403, "此设备没有该操作的权限")
        extra = {"files"} if device.agent and kind == "send" and "files" in data else set()
        if kind == "send" and "model_choice" in data:
            require(not extra and re.fullmatch(r"[a-f0-9]{64}", data["model_choice"]), 400,
                    "当前模型仅支持文字，请核对电脑上的选择")
            extra.add("model_choice")
        require(set(data) == _FIELDS[kind] | {"request", "device"} | extra and _ID.fullmatch(data["request"]),
                400, "操作信息不完整，请重新核对")
        require(device.id == data["device"], 409, _CONFLICT)
        if "reply" in data:
            require(_ID.fullmatch(data["reply"]), 400, "请选择正在进行的回复")
        if "revision" in data:
            require(re.fullmatch(r"[0-9]{1,18}", data["revision"]), 400, "缺少会话版本")
        if "task" in data:
            require(re.fullmatch(r"[\w.:-]{1,120}", data["task"]) and
                    re.fullmatch(r"[a-f0-9]{64}", data["version"]), 400, "请重新选择任务")
        if "message" in data:
            try:
                text = validate_chat_message(data["message"])
                require(text.strip() and "\0" not in text and len(text) <= 8000 and text.encode(),
                        400, "请输入 1 到 8000 字的文字")
                require((device.agent or allows_inline_suggestion(text)) and visible_text(text) == text.strip(),
                        400, "只支持普通文字，请移除文件引用、电脑路径或凭据")
            except (ChatInputLimitError, UnicodeError):
                raise HTTPException(400, "请检查消息长度和内容") from None
        return cls(WorkspaceContext(**reader.account, workspace_id=device.selection.workspace), device,
                   kind, "phone-" + data["request"], drafts._hash(json.dumps([kind, data], sort_keys=True)),
                   data.get("message", "").strip(), int(data.get("revision", -1)), data.get("reply", ""),
                   data.get("task", ""), data.get("version", ""), data.get("files", ""),
                   data.get("model_choice", ""))

    @property
    def sid(self):
        return self.device.selection.session

    @property
    def prefix(self):
        # '@' cannot be selected as a draft id by the desktop editor.
        return f"@phone/{self.device.id}/{self.device.access}/{self.device.selection.created}/"

    def _record(self, command, state):
        with drafts._open(self.owner, self.sid, read_only=command == "read") as (db, scope, generation):
            db.row_factory = sqlite3.Row
            require(generation == self.device.selection.generation, 409, _CONFLICT)
            if command == "read" and not db.execute(
                    "SELECT 1 FROM sqlite_schema WHERE name='desktop_pending'").fetchone():
                return None
            row = db.execute("SELECT * FROM desktop_pending WHERE request_id=?", (self.request,)).fetchone()
            if not row:
                if command == "read":
                    return None
                require(command == "reserve", 409, _CONFLICT)
                # The normal desktop_text_receipt trigger in the session DB
                # proves user-message admission, even on a lost HTTP reply.
                chat = self.kind in ("send", "continue")
                mid = str(uuid.uuid4()) if chat else None
                db.execute("""INSERT INTO desktop_pending
                    (request_id,scope,session_id,draft_id,revision,text,kind,digest,message_id)
                    VALUES(?,?,?,?,?,?,?,?,?)""",
                    (self.request, scope, self.sid, self.prefix + self.kind + "/" + self.request,
                     self.revision, "", "chat" if chat else self.kind, self.signature, mid))
                return mid
            require(row["scope"] == scope and row["session_id"] == self.sid
                    and row["draft_id"].startswith(self.prefix)
                    and (self.kind == "receipt" or row["digest"] == self.signature), 409, _CONFLICT)
            require(command != "reserve", 409, "这次操作已有回执，请先核对")
            if command == "settle":
                db.execute("UPDATE desktop_pending SET result=? WHERE request_id=? AND result IS NULL",
                           (state, self.request))
                return
            kind = row["draft_id"][len(self.prefix):].split("/")[0]
            status = row["result"] or ("accepted" if row["accepted_revision"] is not None else "unknown")
            if kind in ("queue", "steer"):
                guide = db.execute("""SELECT status FROM guidance_items WHERE session_id=?
                    AND client_request_id=? AND tenant_id=? AND user_id=? AND workspace_id=?
                    AND source_run_id GLOB ? AND mode=?""", (self.sid, self.request,
                    self.owner.tenant_id, self.owner.user_id, self.owner.workspace_id,
                    PHONE_FOREGROUND + "*", kind)).fetchone()
                if guide:
                    status = {"applied": "consumed" if kind == "queue" else "merged",
                              "failed": "unapplied", "cancelled": "unapplied",
                              "superseded": "unapplied"}.get(guide[0], "queued" if kind == "queue" else "accepted")
            return dict(request=self.request[6:], action=kind, status=status,
                        message=row["message_id"] if row["accepted_revision"] is not None else None)

    async def record(self, command="read", state=None):
        for delay in (0, .02, .06, .14, .3):
            if delay:
                await asyncio.sleep(delay)
            try:
                return await asyncio.to_thread(self._record, command, state)
            except StateLockBusy:
                continue
            except HTTPException as exc:
                if exc.status_code == 409 and exc.detail in ("workspace_unavailable", "session_unavailable"):
                    raise HTTPException(409, "会话暂不可用，请核对电脑上的工作区") from None
                raise
        raise HTTPException(503, "电脑正在保存会话，请稍后核对")
