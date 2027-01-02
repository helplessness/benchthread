"""One desktop loop owns pairing. A URL, a short code and an unconfirmed cookie grant no reads."""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from fastapi import HTTPException

from ...maintenance.paths import read_json, write_json

INVITE_SECONDS = 120
BIND_SECONDS = 30 * 86400
SOCKET_SECONDS = 20
MAX_DEVICES = 12
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
LEVELS = ("view", "chat", "continue", "agent")
SCOPES = ("session", "workspace", "all")


def secret() -> str:
    return secrets.token_urlsafe(32)


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def require(ok, status=403, reason="请在电脑上重新确认连接"):
    if not ok:
        raise HTTPException(status, reason)


@dataclass(frozen=True)
class Selection:
    """A single existing conversation, never a wildcard over future projects."""
    workspace: str
    generation: int
    session: str
    created: float


@dataclass(frozen=True)
class Options:
    scope: str = "session"
    approvals: bool = False
    computer: bool = False
    screen: bool = False
    delete_sessions: bool = False

    def validate(self, access: str):
        require(self.scope in SCOPES and access in LEVELS and
                all(type(v) is bool for v in (self.approvals, self.computer, self.screen, self.delete_sessions))
                and (not self.screen or self.computer)
                and (access == "agent" or not (self.approvals or self.computer or self.screen or self.delete_sessions)),
                400, "请在电脑上核对手机权限")
        return self


@dataclass(frozen=True)
class Device:
    id: str
    label: str
    proof: str
    selection: Selection
    until: int
    # Missing in existing v1 records. A reconnect must never upgrade a viewer.
    access: str = "view"

    options: Options = Options()

    def __post_init__(self):
        self.options.validate(self.access)

    def permits(self, target: Selection):
        if self.options.scope == "all":
            return True
        if self.options.scope == "workspace":
            return (target.workspace, target.generation) == (self.selection.workspace, self.selection.generation)
        return target == self.selection

    @property
    def focus(self):
        # Include the generation and initial creation time. Late requests from
        # another tab can never follow the user to a different conversation.
        return digest(f"{self.proof}:{self.selection!r}")[:32]

    @property
    def agent(self):
        return self.access == "agent"

    def summary(self):
        return dict(id=self.id, name=self.label, expires=self.until, session=self.selection.session,
                    workspace=self.selection.workspace, access=self.access, options=asdict(self.options))


@dataclass
class Invite:
    code_hash: str
    selection: Selection
    until: int
    handle: str
    claimant: str = ""
    label: str = ""
    check: str = ""
    approved: bool = False
    issued_hash: str = ""
    access: str = "view"
    options: Options = Options()
    app_key: str = ""
    remember: bool = False


class Bindings:
    """Persist only verifiers outside the workspace and its data snapshots.

    A listener has a single owner and origin. No await between validation, mutation and
    commit. No old generation is imported across restoration or a channel change.
    """
    @staticmethod
    def _path(directory, owner):
        from .host import check_record, private_directory
        private_directory(directory)
        require(owner["channel"] in ("lan", "quick", "official", "lab"))
        path = directory / ("phone-" + owner["channel"] + ".json")
        check_record(path)
        return path

    @classmethod
    def retained(cls, directory, principal, *, remove=None, clock=time.time):
        """List or revoke before re-opening a listener. Only the current installation can resume."""
        path = cls._path(directory, principal)
        if not path.exists() and not path.is_symlink():
            return None, []
        doc = read_json(path)
        require(doc.get("version") == 1, 409, "设备记录需要核对")
        owner = doc["owner"]
        if (doc.get("closed_cleanly") is not True or principal["channel"] == "quick"
                or any(owner.get(key) != expected for key, expected in principal.items())):
            return None, []
        devices = [Device(**{**row, "selection": Selection(**row["selection"]),
                             "options": Options(**row.get("options", {}))}) for row in doc["devices"]
                   if clock() < row["until"] and row["id"] != remove]
        if remove is not None:
            write_json(path, {**doc, "devices": [asdict(d) for d in devices]})
        return owner if devices else None, devices

    def __init__(self, directory: Path, owner: dict, *, clock=time.time):
        # A Quick Tunnel's hostname is leased only for the life of its
        # connector. Never write its origin or device verifiers to disk.
        self.path = None if owner["channel"] == "quick" else self._path(directory, owner)
        self.owner = owner
        self.clock = clock
        self.enabled = True
        self.locked = False
        self.invite: Invite | None = None
        saved = self.retained(directory, owner, clock=clock)[1] if self.path else []
        self.devices: dict[str, Device] = {d.id: d for d in saved}
        self.apps = None
        if owner["channel"] == "quick":
            from .paired import PairedApps
            self.apps = PairedApps(directory, owner, clock=clock)
            self.devices.update({key: entry[0] for key, entry in self.apps.grants.items()})
        self.tickets: dict[str, tuple[str, float, bool]] = {}
        # An unexpected process exit, including a failed revocation write, can
        # never reactivate a stale binding on the next boot.
        self._save()

    def _save(self, *, closed=False):
        if self.path is None:
            return
        try:
            write_json(self.path, {"version": 1, "owner": self.owner, "closed_cleanly": closed,
                                   "devices": [asdict(d) for d in self.devices.values()
                                               if not closed or not d.agent]})
        except Exception:
            self.enabled = False
            self.invite = None
            self.devices.clear()
            self.tickets.clear()
            raise

    def prune(self):
        now = self.clock()
        if self.invite and now >= self.invite.until:
            self.invite = None
        self.tickets = {k: v for k, v in self.tickets.items() if v[1] > now}
        self.devices = {k: v for k, v in self.devices.items() if v.until > now}
        if self.apps:
            for expired in self.apps.grants.keys() - self.devices.keys():
                self.apps.forget(expired)

    def info(self):
        self.prune()
        invite = self.invite
        return {
            "devices": [dict(d.summary(), remembered=bool(self.apps and d.id in self.apps.grants))
                        for d in self.devices.values()],
            "pending": dict(id=invite.handle, code=invite.check, name=invite.label, expires=invite.until,
                            session=invite.selection.session, access=invite.access,
                            options=asdict(invite.options), approved=invite.approved,
                            android=bool(invite.app_key)) if invite else None,
        }

    def offer(self, selection: Selection, access: str = "view", options: Options = Options()):
        self.prune()
        require(access in LEVELS, 400, "请选择手机权限")
        require(self.enabled and not self.locked)
        require(len(self.devices) < MAX_DEVICES, 409, "请先移除一台不再使用的设备")
        token = secret()
        self.invite = Invite(digest(token), selection, int(self.clock()) + INVITE_SECONDS,
                             secrets.token_hex(12), access=access, options=options.validate(access))
        return token

    def _pending(self) -> Invite:
        self.prune()
        require(self.enabled and not self.locked and self.invite, 410, "此二维码已失效，请在电脑上刷新")
        return self.invite

    def request(self, token: str, name: str, app_key: str = ""):
        invite = self._pending()
        require(TOKEN.fullmatch(token) and hmac.compare_digest(digest(token), invite.code_hash),
                410, "此二维码已失效，请在电脑上刷新")
        require(not invite.claimant, 409, "另一台设备正在连接，请在电脑上刷新二维码")
        if app_key:
            from .paired import check_code, key_for
            require(self.apps and name == "Android", 400, "请在电脑上选择远程访问，再用 App 扫码")
            key_for(app_key)
        proof = secret()
        # A decision must refer to the claim shown on the computer, never a stale QR action.
        invite.handle = secrets.token_hex(12)
        invite.label = name if name in ("iPhone", "iPad", "Android") else "手机浏览器"
        invite.claimant = digest(proof)
        invite.check = f"{secrets.randbelow(1_000_000):06d}"
        result = dict(request=proof, expires=invite.until, access=invite.access, options=asdict(invite.options))
        if app_key:
            invite.app_key = app_key
            invite.label = "Android App"
            result["desktopKey"] = self.apps.public
            invite.check = check_code(token, app_key, self.apps.public, proof)
        return dict(result, code=invite.check)

    def decide(self, handle: str, approved: bool, access: str = "view", options: Options = Options(), *, remember=False):
        invite = self._pending()
        require(invite.handle == handle, 409, "连接请求已变更")
        if not approved:
            self.invite = None
            return
        require(invite.claimant and not invite.approved, 409, "请求已处理或尚未发起")
        require(access == invite.access and options == invite.options, 409, "手机权限已变更，请重新确认")
        require(type(remember) is bool and (not remember or invite.app_key), 400)
        invite.remember = remember
        invite.approved = True

    def poll(self, proof: str, cookie: str = "") -> str | None:
        invite = self._pending()
        require(TOKEN.fullmatch(proof) and hmac.compare_digest(digest(proof), invite.claimant))
        if not invite.approved:
            return None
        # Lost responses never mint a second credential for the same invite.
        if invite.issued_hash:
            require(TOKEN.fullmatch(cookie) and hmac.compare_digest(digest(cookie), invite.issued_hash),
                    410, "连接中断，请在电脑上刷新二维码")
            return cookie
        cookie = secret()
        invite.issued_hash = digest(cookie)
        return cookie

    def activate(self, cookie: str) -> Device:
        known = self.identify(cookie, required=False)
        if known:
            return known
        invite = self.activation_claim(cookie)
        device = Device(secrets.token_hex(16), invite.label, invite.issued_hash,
                        invite.selection, int(self.clock()) + BIND_SECONDS, invite.access, invite.options)
        if invite.remember:
            device = self.apps.add(device, invite.app_key)
        self.invite = None
        self.devices[device.id] = device
        self._save()
        return device

    def activation_claim(self, cookie: str):
        invite = self._pending()
        require(invite.approved and TOKEN.fullmatch(cookie) and
                hmac.compare_digest(digest(cookie), invite.issued_hash))
        return invite

    def identify(self, cookie: str, *, required=True) -> Device | None:
        self.prune()
        if self.enabled and TOKEN.fullmatch(cookie):
            hashed = digest(cookie)
            for device in self.devices.values():
                verifier = (self.apps.cookies.get(device.id, "") if self.apps and device.id in self.apps.grants
                            else device.proof)
                if hmac.compare_digest(hashed, verifier):
                    return device
        if required:
            raise HTTPException(401, "连接已失效，请在电脑上重新配对")
        return None

    def check(self, device: Device):
        original = self.devices.get(device.id)
        require(self.enabled and original and self.clock() < original.until and (
            original is device or (original.options.scope != "session" and original.permits(device.selection)
            and original == replace(device, selection=original.selection))), 401)

    def ticket(self, device: Device, *, delta: bool = False) -> str:
        self.prune()
        self.check(device)
        require(sum(item[0] == device.id for item in self.tickets.values()) < 6, 429, "稍后再试")
        token = secret()
        self.tickets[digest(token)] = device.id, self.clock() + SOCKET_SECONDS, delta
        return token

    def consume(self, device: Device, token: str):
        self.prune()
        self.check(device)
        require(TOKEN.fullmatch(token))
        key = digest(token)
        require(self.tickets.get(key, (None,))[0] == device.id)
        return self.tickets.pop(key)[2]

    def revoke(self, device_id: str):
        self.devices.pop(device_id, None)
        if self.apps:
            self.apps.forget(device_id)
        self.tickets = {k: v for k, v in self.tickets.items() if v[0] != device_id}
        self._save()

    def lock(self, locked: bool):
        self.locked = locked
        if locked:
            self.invite = None

    def close(self, *, retain: bool):
        self.enabled = False
        self.invite = None
        self.tickets.clear()
        if not retain:
            self.devices.clear()
            if self.apps:
                self.apps.forget()
        self._save(closed=True)
        self.devices.clear()
