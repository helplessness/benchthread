"""Owner-scoped delivery receipts. Never store message bodies or authorization codes here."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time


def delivery_hash(app_id: str, sender: str, chat: str, mid: str) -> str:
    """Identify one delivered event across independent profiles, without its text."""
    return hashlib.sha256("\n".join((app_id, sender, chat, mid)).encode()).hexdigest()


def prior_deliveries() -> frozenset[str]:
    # Optional offline handoff when moving the same bot between installations.
    # Do not advance a whole chat's cursor: other messages may still be pending.
    root = os.environ.get("TCODE_CONFIG_ROOT")
    if not root:
        return frozenset()
    path = Path(root) / "feishu-delivered.sha256"
    if not path.is_file():
        return frozenset()
    with path.open(encoding="ascii") as source:
        return frozenset(line.strip() for line in source if re.fullmatch(r"[0-9a-f]{64}", line.strip()))


def initialize(db: sqlite3.Connection) -> None:
    db.executescript("""
        CREATE TABLE IF NOT EXISTS message_receipts (
            scope TEXT NOT NULL, mid TEXT NOT NULL, received_at REAL NOT NULL,
            channel TEXT NOT NULL, source TEXT NOT NULL, kind TEXT NOT NULL,
            reason TEXT NOT NULL, PRIMARY KEY(scope, mid)
        );
        CREATE INDEX IF NOT EXISTS receipt_time ON message_receipts(scope, received_at DESC);
        CREATE INDEX IF NOT EXISTS delivery_request ON outbox(request_id);
    """)


def record(db, scope, mid, channel, source, kind, reason=""):
    with db:
        db.execute("""INSERT INTO message_receipts VALUES (?,?,?,?,?,?,?)
            ON CONFLICT(scope,mid) DO UPDATE SET reason='',kind=excluded.kind,source=excluded.source
            WHERE message_receipts.reason!='' AND excluded.reason=''""",
                   (scope, mid, time.time(), channel, source, kind, reason))
        db.execute("""DELETE FROM message_receipts WHERE rowid IN (
            SELECT rowid FROM message_receipts WHERE scope=? ORDER BY received_at DESC,rowid DESC LIMIT -1 OFFSET 200
        )""", (scope,))


def recent(db: sqlite3.Connection, scope: str, limit: int = 20) -> list[dict]:
    # The receipt records entry only. Read live state from the existing inbox and
    # outbox so retries, shutdowns and final replacements cannot diverge from it.
    rows = db.execute("""
        SELECT r.rowid AS id,r.*,i.status AS admission,d.number AS session_number
        FROM message_receipts r
        LEFT JOIN inbox i ON i.id=r.mid AND r.reason=''
        LEFT JOIN dm_sessions d ON d.conversation=i.conversation
        WHERE r.scope=? ORDER BY r.received_at DESC,r.rowid DESC LIMIT ?
    """, (scope, limit)).fetchall()
    records = []
    for row in rows:
        item = dict(row)
        mid = item.pop("mid")
        item.pop("scope")
        item.update(stage="ignored", delivery="", attempts=0, retry_at=0, delivered_at=0)
        records.append(item)
        if item["reason"]:
            continue
        item["stage"] = item["admission"] or "received"
        deliveries = db.execute("""
            SELECT status,stage,attempts,retry_at,sent_at,task_done FROM outbox
            WHERE request_id=? ORDER BY rowid
        """, (mid,)).fetchall()
        if not deliveries:
            continue
        for sent in deliveries:
            if sent["stage"]:
                item["stage"] = sent["stage"]
        states = {x["status"] for x in deliveries}
        item["attempts"] = sum(x["attempts"] for x in deliveries)
        if "failed" in states or "denied" in states:
            item["delivery"] = "failed" if "failed" in states else "denied"
        elif "pending" in states:
            item["retry_at"] = max(x["retry_at"] for x in deliveries if x["status"] == "pending")
            item["delivery"] = "retrying" if item["retry_at"] else "pending"
        else:
            item["delivery"] = "sent"
            item["delivered_at"] = max(x["sent_at"] for x in deliveries)
    return records


async def check(cli, config, service, workspace: str, bound: bool) -> dict:
    """Read-only probes. Local consumers alone cannot prove event subscription or delivery."""
    started = time.time()
    checks = []

    def add(name, status, detail):
        checks.append(dict(name=name, status=status, detail=detail))

    try:
        await asyncio.wait_for(cli.verify(config), timeout=20)
    except FileNotFoundError:
        add("飞书鉴权", "failed", "找不到 lark-cli，请安装或检查服务端的可执行文件路径。")
    except ValueError:
        add("飞书鉴权", "failed", "应用、机器人身份或 CLI 模式不匹配，请核对凭据和机器人能力。")
    except (TimeoutError, OSError, RuntimeError, TypeError, IndexError, AttributeError):
        add("飞书鉴权", "failed", "未能查询飞书机器人信息，请检查网络、凭据和平台访问策略后重试。")
    else:
        add("飞书鉴权", "ok", "已通过飞书接口核对应用和机器人身份。")
    add("任务工作区", "ok" if workspace else "failed",
        f"{workspace} 可用。" if workspace else "工作区无权访问或已停用，请重新选择。")
    if not service or service.connection_status in {"stopped", "retrying"}:
        add("消息监听", "failed", "正在断线重连，请稍后复查。" if service and service.connection_status == "retrying"
            else "服务未监听，请启动连接后复查。")
    else:
        try:
            report = json.loads(await asyncio.wait_for(
                cli.raw("event", "status", "--current", "--json"), timeout=8))
            keys = {c["event_key"] for app in report["apps"]
                    if app.get("app_id") == config.app_id and app.get("running")
                    for c in app.get("consumers", [])}
            if "im.message.receive_v1" not in keys:
                add("消息监听", "failed", "未发现消息监听进程，请重新连接。")
            elif "card.action.trigger" not in keys:
                add("消息监听", "warn", "消息监听已启动，未检测到审批卡片监听。")
            else:
                add("消息监听", "ok", "本机消息与审批卡片监听已启动。")
        except (TimeoutError, OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError):
            add("消息监听", "warn", "无法读取 CLI 监听状态，请检查 lark-cli 版本并用私聊验证。")
    add("身份绑定", "ok" if bound else "warn", "已绑定飞书身份。" if bound else "按第 4 步完成私聊绑定。")
    return {"started_at": started, "checks": checks}
