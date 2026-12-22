"""In-process Unix-socket authority for external Harness bridge calls."""

from __future__ import annotations

import asyncio
import json
import hmac
import re
import secrets
import socket
import sys

from ..local_ipc import check_peer, socket_directory, socket_identity
from pathlib import Path
from typing import Any

from ..platform_capabilities.models import PlatformCapabilitySnapshot
from ..platform_capabilities.tokens import (
    BridgeTokenRecord,
    BridgeTokenStore,
)
from .audit import append_bridge_audit
from .transports.stdio_mcp import action_proof
from .tools import BridgeToolError, BridgeTools, TOOL_CAPABILITIES, visible_tool_definitions


class PlatformBridgeRuntime:
    """Owns opaque tokens and performs every privileged operation in TCode."""

    def __init__(self) -> None:
        self.tokens = BridgeTokenStore()
        self.tools = BridgeTools()
        self._server: asyncio.AbstractServer | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._socket_path = ""
        self._lock = asyncio.Lock()
        self._identity = None
        self._clients = set()
        self._issued: dict[str, tuple[str, set[str]]] = {}

    @property
    def socket_path(self) -> str:
        return self._socket_path

    def _owned(self) -> bool:
        if not self._socket_path or not self._identity:
            return False
        try:
            return socket_identity(Path(self._socket_path)) == self._identity
        except OSError:
            return False

    def close(self) -> None:
        if self._server:
            self._server.close()
            self._server = None
        for client in tuple(self._clients):
            client.close()
        if self._owned():
            path = Path(self._socket_path)
            path.unlink()
            try:
                path.parent.rmdir()  # Never remove any other contents.
            except OSError:
                pass
        self.tokens = BridgeTokenStore()
        self._issued.clear()
        self._socket_path = ""
        self._identity = None

    async def ensure_started(self) -> str:
        loop = asyncio.get_running_loop()
        async with self._lock:
            if self._server and self._server.is_serving() and self._loop is loop:
                if not self._owned():
                    raise PermissionError("Local bridge replaced")
                return self._socket_path
            self.close()
            path = socket_directory() / "bridge.sock"
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                # Pre-bind. start_unix_server(path=...) can unlink an existing socket.
                listener.bind(str(path))
                path.chmod(0o600)
                self._identity = socket_identity(path)
                self._socket_path = str(path)
                options = {"cleanup_socket": False} if sys.version_info >= (3, 13) else {}
                self._server = await asyncio.start_unix_server(
                    self._handle_connection, sock=listener, limit=2_100_000, **options,
                )
            except BaseException:
                listener.close()
                self.close()
                raise
            self._loop = loop
            return self._socket_path

    async def issue(
        self,
        snapshot: PlatformCapabilitySnapshot,
        context: Any,
    ) -> tuple[str, str]:
        socket_path = await self.ensure_started()
        expires_at = _parse_timestamp(snapshot.expires_at)
        token, record = self.tokens.issue(
            snapshot,
            context,
            expires_at=expires_at,
            max_calls=snapshot.max_calls,
        )
        append_bridge_audit(
            context.workdir,
            event="token.issued",
            snapshot_id=snapshot.snapshot_id,
            token_id=record.token_id,
            runtime_id=snapshot.runtime_id,
            session_id=snapshot.session_id,
            run_id=snapshot.run_id,
            status="active",
            details={
                "capabilities": snapshot.active_capability_ids(),
                "expires_at": snapshot.expires_at,
                "max_calls": snapshot.max_calls,
            },
        )
        self._issued[record.token_id] = token, set()
        return token, socket_path

    def revoke(self, token: str, reason: str) -> bool:
        try:
            record = self.tokens.validate(token)
        except Exception:
            record = None
        changed = self.tokens.revoke(token, reason)
        self._issued.pop(self.tokens.token_id(token), None)
        if record is not None:
            append_bridge_audit(
                record.context.workdir,
                event="token.revoked",
                snapshot_id=record.snapshot.snapshot_id,
                token_id=record.token_id,
                runtime_id=record.snapshot.runtime_id,
                session_id=record.snapshot.session_id,
                run_id=record.snapshot.run_id,
                status="revoked",
                details={"reason": reason},
            )
        return changed

    async def dispatch(self, request: dict[str, Any]) -> dict[str, Any]:
        token = str(request.get("token") or "")
        action = str(request.get("action") or "")
        if action == "list":
            record = self.tokens.validate(token)
            active = set(record.snapshot.active_capability_ids())
            return {
                "snapshot": record.snapshot.public_dict(),
                "tools": visible_tool_definitions(active),
                "remaining_calls": record.remaining_calls,
            }
        if action != "call":
            raise BridgeToolError("Unknown bridge action", code="bridge_action_invalid")
        name = str(request.get("name") or "").strip()
        capability_id = TOOL_CAPABILITIES.get(name)
        if not capability_id:
            raise BridgeToolError("Bridge tool is not published", code="bridge_tool_not_found")
        record = self.tokens.consume(token, capability_id)
        arguments = request.get("arguments")
        if not isinstance(arguments, dict):
            raise BridgeToolError("Tool arguments must be an object", code="bridge_arguments_invalid")
        append_bridge_audit(
            record.context.workdir,
            event="tool.started",
            snapshot_id=record.snapshot.snapshot_id,
            token_id=record.token_id,
            runtime_id=record.snapshot.runtime_id,
            session_id=record.snapshot.session_id,
            run_id=record.snapshot.run_id,
            capability_id=capability_id,
            tool_name=name,
            status="running",
            details={"argument_digest": _digest(arguments)},
        )
        try:
            result = await self.tools.call(name, arguments, record)
        except Exception as exc:
            append_bridge_audit(
                record.context.workdir,
                event="tool.finished",
                snapshot_id=record.snapshot.snapshot_id,
                token_id=record.token_id,
                runtime_id=record.snapshot.runtime_id,
                session_id=record.snapshot.session_id,
                run_id=record.snapshot.run_id,
                capability_id=capability_id,
                tool_name=name,
                status="error",
                details={"error_code": str(getattr(exc, "code", type(exc).__name__))},
            )
            raise
        append_bridge_audit(
            record.context.workdir,
            event="tool.finished",
            snapshot_id=record.snapshot.snapshot_id,
            token_id=record.token_id,
            runtime_id=record.snapshot.runtime_id,
            session_id=record.snapshot.session_id,
            run_id=record.snapshot.run_id,
            capability_id=capability_id,
            tool_name=name,
            status="completed",
            details={"result_digest": _digest(result)},
        )
        return {"result": result, "remaining_calls": record.remaining_calls}

    async def _handle_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        if len(self._clients) >= 32 or not self._owned():
            writer.close()
            return
        self._clients.add(writer)
        try:
            check_peer(writer)
            await self._exchange(reader, writer)
        finally:
            self._clients.discard(writer)
            writer.close()

    async def _exchange(self, reader, writer):
        response: dict[str, Any]
        try:
            nonce = secrets.token_hex(24)
            writer.write((nonce + "\n").encode())
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), timeout=10)
            if not line or len(line) > 2_000_000:
                raise BridgeToolError("Bridge request exceeds the size limit", code="bridge_request_too_large")
            packet = json.loads(line)
            if not isinstance(packet, dict) or not isinstance(packet.get("request"), dict):
                raise BridgeToolError("Bridge request must be an object", code="bridge_request_invalid")
            request = packet["request"]
            request_id = str(packet.get("request_id", ""))
            lease = self._issued.get(str(packet.get("key", "")))
            if (writer not in self._clients or writer.is_closing() or not self._owned() or not lease
                    or not re.fullmatch("[a-f0-9]{32}", request_id) or request_id in lease[1]
                    or not hmac.compare_digest(str(packet.get("proof", "")).encode(),
                                               action_proof(lease[0], nonce, request_id, request).encode())):
                raise PermissionError("Invalid local bridge challenge")
            # Only a caller with a current grant can add a request to this set.
            self.tokens.validate(lease[0])
            if len(lease[1]) >= 100_000:
                raise PermissionError("Bridge request limit")
            lease[1].add(request_id)
            response = {"ok": True, **await self.dispatch({**request, "token": lease[0]})}
        except Exception as exc:
            response = {
                "ok": False,
                "error": {
                    "code": str(getattr(exc, "code", "bridge_request_failed")),
                    "message": str(exc)[:2000] or type(exc).__name__,
                },
            }
        try:
            writer.write(
                json.dumps(response, ensure_ascii=False, separators=(",", ":")).encode()
                + b"\n"
            )
            await asyncio.wait_for(writer.drain(), 10)
        finally:
            writer.close()
            await writer.wait_closed()


def _digest(value: Any) -> str:
    return "sha256:" + __import__("hashlib").sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode()
    ).hexdigest()


def _parse_timestamp(value: str) -> float:
    from datetime import datetime

    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()


platform_bridge_runtime = PlatformBridgeRuntime()


__all__ = ["PlatformBridgeRuntime", "platform_bridge_runtime"]
