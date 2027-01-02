"""An approved Android device can prove possession after a desktop restart.

The saved grant is scoped to one installation, recovery cycle, local account and
route policy. Browser cookies and tunnel hostnames are never recovery credentials.
"""
from __future__ import annotations

import base64
import binascii
import hmac
import re
import secrets
import time
from dataclasses import asdict, replace

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from ...maintenance.paths import read_json, write_json
from .host import check_record, private_directory
from .access import Device, MAX_DEVICES, Options, Selection, TOKEN, digest, require, secret

SIGN = ec.ECDSA(hashes.SHA256())
FORMAT = serialization.Encoding.DER


def encode(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def decode(text):
    require(isinstance(text, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,256}", text), 400)
    try:
        return base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)
    except (ValueError, binascii.Error):
        require(False, 400, "设备信息无效")


def key_for(text):
    try:
        key = serialization.load_der_public_key(decode(text))
    except (TypeError, ValueError):
        require(False, 400, "设备信息无效")
    require(isinstance(key, ec.EllipticCurvePublicKey) and isinstance(key.curve, ec.SECP256R1), 400)
    return key


def transcript(*parts):
    return ("BenchThread/v1\n" + "\n".join(parts)).encode("utf-8")


def check_code(invitation, app_key, desktop_key, claim):
    code = digest(transcript("pair", invitation, app_key, desktop_key, claim).decode())
    return f"{int(code[:8], 16) % 1_000_000:06d}"


class PairedApps:
    def __init__(self, directory, principal, *, clock=time.time):
        private_directory(directory)
        self.path = directory / "phone-apps.json"
        check_record(self.path)
        self.owner = {k: v for k, v in principal.items() if k not in {"origin", "identity"}}
        self.clock = clock
        self.private = None
        self.grants = {}
        self.challenges = {}
        self.cookies = {}
        if not self.path.exists() and not self.path.is_symlink():
            return
        doc = read_json(self.path)
        require(doc.get("version") == 1, 409, "请核对电脑上的移动设备记录")
        if self.owner != doc["owner"]:
            return
        self.private = serialization.load_der_private_key(decode(doc["key"]), password=None)
        require(isinstance(self.private, ec.EllipticCurvePrivateKey)
                and isinstance(self.private.curve, ec.SECP256R1), 409)
        for row in doc["apps"]:
            data = row["grant"]
            grant = Device(**{**data, "selection": Selection(**data["selection"]),
                              "options": Options(**data["options"])})
            last = Selection(**row["last"])
            require(grant.permits(last) and len(self.grants) < MAX_DEVICES, 409)
            key_for(row["public"])
            if self.clock() < grant.until:
                self.grants[grant.id] = (grant, last, row["public"])

    @property
    def public(self):
        if self.private is None:
            self.private = ec.generate_private_key(ec.SECP256R1())
        return encode(self.private.public_key().public_bytes(FORMAT, serialization.PublicFormat.SubjectPublicKeyInfo))

    @property
    def fingerprint(self):
        return digest(self.public)[:32]

    def _save(self):
        docs = [dict(grant=asdict(grant), last=asdict(last), public=public)
                for grant, last, public in self.grants.values() if grant.until > self.clock()]
        key = encode(self.private.private_bytes(FORMAT, serialization.PrivateFormat.PKCS8,
                                                 serialization.NoEncryption()))
        write_json(self.path, dict(version=1, owner=self.owner, key=key, apps=docs))

    def add(self, device, key):
        key_for(key)
        # Keep the focus stable for receipt and draft recovery. Never persist
        # the verifier of a live cookie, even for Android.
        self.cookies[device.id] = device.proof
        grant = replace(device, proof=secrets.token_hex(32))
        self.grants[grant.id] = grant, grant.selection, key
        try:
            self._save()
        except Exception:
            self.grants.pop(grant.id, None)
            self.cookies.pop(grant.id, None)
            raise
        return grant

    def remember(self, device):
        if device.id not in self.grants:
            return
        grant, last, public = self.grants[device.id]
        require(grant.permits(device.selection), 403)
        if last != device.selection:
            self.grants[device.id] = grant, device.selection, public
            try:
                self._save()
            except Exception:
                self.grants[device.id] = grant, last, public
                raise

    def forget(self, device_id=None):
        if device_id not in self.grants and (device_id or not self.grants):
            return
        for key in [device_id] if device_id else list(self.grants):
            self.cookies.pop(key, None)
            self.grants.pop(key, None)
        try:
            self._save()
        except Exception:
            # Never restore stale rights on clean restart after a failed revoke.
            from ...maintenance.paths import sync_dir
            self.path.unlink(missing_ok=True)
            sync_dir(self.path.parent)
            raise

    def challenge(self, origin, nonce):
        require(self.private and TOKEN.fullmatch(nonce), 404, "电脑尚未记住设备")
        now = self.clock()
        self.challenges = {k: v for k, v in self.challenges.items() if v[1] > now}
        require(len(self.challenges) < 100, 429)
        challenge = secret()
        self.challenges[challenge] = nonce, now + 30
        message = transcript("desktop", origin, nonce, challenge)
        return dict(challenge=challenge, signature=encode(self.private.sign(message, SIGN)))

    def resume(self, origin, data):
        challenge, device_id = data["challenge"], data["device"]
        nonce, until = self.challenges.pop(challenge, ("", 0))
        require(until > self.clock() and TOKEN.fullmatch(challenge) and
                TOKEN.fullmatch(data["nonce"]) and hmac.compare_digest(nonce, data["nonce"]), 409, "请重新连接")
        require(device_id in self.grants, 401, "此设备已移除或配对已过期")
        grant, _, public = self.grants[device_id]
        require(grant.until > self.clock(), 401, "配对已过期")
        try:
            message = transcript("android", origin, nonce, challenge, device_id)
            key_for(public).verify(decode(data["signature"]), message, SIGN)
        except (ValueError, InvalidSignature):
            require(False, 403, "请核对手机身份")
        cookie = secret()
        self.cookies[device_id] = digest(cookie)
        return grant, cookie
