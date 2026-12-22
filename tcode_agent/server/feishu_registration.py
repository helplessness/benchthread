"""Short-lived Feishu application registration. Only the local owner may claim it."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import re
import secrets
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
from fastapi import HTTPException
from pydantic import SecretStr


async def exchange(action: str, **fields: str) -> dict:
    # The Feishu SDK device flow uses form data. Pending authorization is HTTP 400.
    async with httpx.AsyncClient(timeout=12) as client:
        result = await client.post("https://accounts.feishu.cn/oauth/v1/app/registration",
                                   data={"action": action, **fields})
    if result.status_code != 400:
        result.raise_for_status()
    data = result.json()
    if not isinstance(data, dict):
        raise ValueError("Invalid registration response")
    return data


@dataclass
class Registration:
    id: str = field(default_factory=lambda: secrets.token_urlsafe(24))
    device: str = field(default="", repr=False)
    expires_at: float = 0
    interval: int = 5
    next_poll: float = 0
    expected_app: str = ""
    app_id: str = ""
    secret: SecretStr | None = None
    timer: asyncio.TimerHandle | None = None
    polling: bool = False


class Registrations:
    """One attempt per owner. Nothing is written to a CLI profile before Save."""

    def __init__(self):
        self.pending: dict[str, Registration] = {}

    def discard(self, owner: str, attempt: str | None = None) -> None:
        item = self.pending.get(owner)
        if item and (attempt is None or item.id == attempt):
            self.pending.pop(owner)
            if item.timer:
                item.timer.cancel()
            item.secret, item.device = None, ""

    def require(self, owner: str, attempt: str) -> Registration:
        item = self.pending.get(owner)
        if not item or item.id != attempt or item.expires_at <= time.time():
            self.discard(owner, attempt)
            raise HTTPException(410, "本次扫码已失效，请重新生成二维码。")
        return item

    async def begin(self, owner: str, expected_app: str = "") -> dict:
        self.discard(owner)
        item = Registration(expected_app=expected_app)
        self.pending[owner] = item
        try:
            data = await exchange("begin", archetype="PersonalAgent", auth_method="client_secret",
                                  request_user_info="open_id")
            url = urlsplit(data["verification_uri_complete"])
            code = parse_qs(url.query).get("user_code", [""])[0]
            if (url.scheme != "https" or url.netloc != "open.feishu.cn"
                    or url.path not in {"/page/launcher", "/page/cli"}
                    or not re.fullmatch(r"[A-Za-z0-9_-]{4,128}", code)
                    or not isinstance(data.get("device_code"), str) or not data["device_code"]):
                raise ValueError("Invalid Feishu registration")
            # Encode the verification URL locally. Never send the device code to the renderer.
            query = {"user_code": code, "from": "sdk", "tp": "sdk", "source": "tcode"}
            if expected_app:
                query["clientID"] = expected_app
            link = f"https://open.feishu.cn{url.path}?" + urlencode(query)
            item.device = data["device_code"]
            ttl = min(600, int(data.get("expire_in") or data.get("expires_in") or 600))
            item.interval = min(60, max(2, int(data.get("interval") or 5)))
            item.next_poll = time.monotonic() + item.interval
            item.expires_at = time.time() + ttl
            self.require(owner, item.id)
            item.timer = asyncio.get_running_loop().call_later(ttl, self.discard, owner, item.id)
            return {"id": item.id, "url": link, "expires_at": item.expires_at, "interval": item.interval,
                    "expected_app": expected_app, "expires_in": ttl}
        except (asyncio.CancelledError, HTTPException):
            self.discard(owner, item.id)
            raise
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            self.discard(owner, item.id)
            raise HTTPException(502, "无法获取飞书二维码，请检查网络后重试，或手动填写应用凭据。") from None

    async def poll(self, owner: str, attempt: str) -> dict:
        item = self.require(owner, attempt)
        if not item.app_id and not item.polling and time.monotonic() >= item.next_poll:
            item.polling = True
            try:
                data = await exchange("poll", device_code=item.device)
                # The owner may have cancelled or started over during the request.
                self.require(owner, attempt)
                error = data.get("error")
                app_id, secret = data.get("client_id"), data.get("client_secret")
                if error == "slow_down":
                    item.interval = min(60, item.interval + 5)
                elif error == "authorization_pending":
                    pass
                elif (not error and isinstance(app_id, str) and re.fullmatch(r"cli_[A-Za-z0-9_-]{1,96}", app_id)
                      and isinstance(secret, str) and secret):
                    if item.expected_app and app_id != item.expected_app:
                        self.discard(owner, attempt)
                        raise HTTPException(409, "飞书返回的应用与指定的 App ID 不符，已取消本次接入。")
                    item.app_id, item.secret, item.device = app_id, SecretStr(secret), ""
                else:
                    self.discard(owner, attempt)
                    if error in {"expired_token", "invalid_grant"}:
                        raise HTTPException(410, "二维码已过期，请重新生成。")
                    if error == "access_denied":
                        raise HTTPException(403, "飞书授权已取消或被拒绝，请核对组织和应用权限。")
                    raise HTTPException(400, "授权未完成，请使用国内飞书扫码或改用手动配置。")
            except (httpx.HTTPError, ValueError):
                raise HTTPException(502, "暂时无法确认授权状态，将自动重试。") from None
            finally:
                item.polling = False
                item.next_poll = time.monotonic() + item.interval
        return {"app_id": item.app_id, "interval": item.interval}
