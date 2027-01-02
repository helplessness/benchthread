"""Opt-in I2 test enrollment. No account cookies, workspace data or provider keys."""
from __future__ import annotations

import asyncio
import json
import re
import ssl
import time
from uuid import UUID, uuid4

import httpx
from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding
from fastapi import HTTPException

from ...maintenance.paths import digest as fingerprint, read_json, sync_dir, write_json
from .access import TOKEN, digest, require, secret
from .host import check_record, private_directory, private_file
from .routes import FixedEndpoint, Policy

INVALID = "请核对本机的托管入口测试配置与专用证书"
CHANGED = "托管入口或电脑身份已变化，请核对原配置"
OFFLINE = "托管入口暂不可用，请检查测试服务与网络后重试"
LAB = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:test|invalid)")
TERMINAL = {"revoked", "expired", "suspended", "conflict"}
ACTIONS = {"official-request", "official-activate", "official-rotate", "official-release", "official-refresh"}


def _uuid(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


def _number(value, minimum=1):
    return type(value) is int and minimum <= value < 2**53


class Profile:
    """Machine-local, deliberately restricted to synthetic zones and one private CA."""
    @staticmethod
    def present():
        return (Policy.folder() / "official-lab.json").is_file()

    def __init__(self):
        folder = Policy.folder()
        private_directory(folder)
        path, ca = folder / "official-lab.json", folder / "official-ca.pem"
        try:
            require(private_file(path) and path.stat().st_size < 2048 and
                    private_file(ca, public=True) and ca.stat().st_size <= 8192, 400, INVALID)
            data = read_json(path)
            require(set(data) == {"issuer", "zone", "port"} and isinstance(data["issuer"], str)
                    and isinstance(data["zone"], str), 400, INVALID)
            self.issuer, self.zone, self.port = data["issuer"], data["zone"], data["port"]
            host, sep, port = self.issuer.removeprefix("https://").partition(":")
            require(self.issuer.startswith("https://") and len(host) <= 253 and LAB.fullmatch(host)
                    and (not sep or (re.fullmatch("[1-9][0-9]{0,4}", port) and int(port) <= 65535))
                    and len(self.zone) <= 216 and LAB.fullmatch(self.zone)
                    and type(self.port) is int and 1024 <= self.port <= 65535, 400, INVALID)
            pem = ca.read_bytes()
            cert, = x509.load_pem_x509_certificates(pem)
            require(b"PRIVATE KEY" not in pem and
                    cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca, 400, INVALID)
            der = cert.public_bytes(Encoding.DER)
            self.pin = fingerprint([data, der.hex()])
            self.context = ssl.create_default_context(cadata=der)
        except (OSError, ValueError, x509.ExtensionNotFound):
            raise HTTPException(400, INVALID) from None

    def client(self):
        return httpx.AsyncClient(verify=self.context, timeout=5, trust_env=False, follow_redirects=False)

    async def call(self, method, path, body=None, *, authorization="", missing=False, pending=False):
        headers = {"Accept-Encoding": "identity"}
        if authorization:
            headers["Authorization"] = authorization
        try:
            async with asyncio.timeout(6), self.client() as client:
                async with client.stream(method, self.issuer + "/v1/addressing/" + path,
                                         headers=headers, json=body) as response:
                    if response.status_code in (401, 410) and authorization.startswith("Connector "):
                        raise HTTPException(410, "托管连接凭据已失效，请关闭访问并刷新开通状态")
                    if pending and response.status_code == 410:
                        return {"state": "expired"}
                    absent = missing and response.status_code == 404
                    require(absent or response.status_code not in (401, 403, 404, 410), 409,
                            "托管授权已失效，请检查开通状态或解除绑定")
                    require(response.status_code != 409, 409, "托管入口状态已变化或正在使用，请刷新后重试")
                    require((absent or response.status_code == 200) and "content-encoding" not in response.headers,
                            503, OFFLINE)
                    raw = bytearray()
                    async for part in response.aiter_bytes():
                        require(len(raw) + len(part) <= 4096, 503, OFFLINE)
                        raw.extend(part)
                    result = json.loads(raw)
                    require(isinstance(result, dict), 503, OFFLINE)
                    if absent:
                        require(result.get("detail") == "pairing_not_found", 409, CHANGED)
                        return {"cancelled": True}
                    return result
        except (TimeoutError, httpx.HTTPError, ValueError, RecursionError):
            raise HTTPException(503, OFFLINE) from None


class Enrollment:
    """The original proof survives interrupted activation, never a route/source switch."""
    def __init__(self, control, user):
        self.path = control.directory / "phone-official.json"
        self.owner = fingerprint([control.state["instance_id"], control.state["cycle"],
                                  user.tenant_id, user.user_id])
        self.record = {}
        if not (self.path.exists() or self.path.is_symlink()):
            return
        private_directory(self.path.parent)
        check_record(self.path)
        require(self.path.stat().st_size < 4096, 409, CHANGED)
        doc = read_json(self.path)
        require(doc.get("version") == 1 and doc.get("owner") == self.owner and _uuid(doc.get("request"))
                and isinstance(doc.get("proof"), str) and TOKEN.fullmatch(doc["proof"])
                and isinstance(doc.get("pin"), str) and isinstance(doc.get("issuer"), str)
                and isinstance(doc.get("state"), str)
                and doc["state"] in TERMINAL | {"starting", "pending", "provisioning", "active", "inactive"}
                and _number(doc.get("port"), 1024) and _number(doc.get("expires_at", 0), 0), 409, CHANGED)
        if "id" in doc:
            require(_uuid(doc["id"]) and _uuid(doc.get("connection_id")) and _uuid(doc.get("operation_id"))
                    and _number(doc.get("binding_version")) and _number(doc.get("generation"), 0)
                    and isinstance(doc.get("origin"), str), 409, CHANGED)
        if "credential" in doc:
            require("id" in doc and doc["state"] == "active" and _number(doc["generation"])
                    and isinstance(doc["credential"], str) and TOKEN.fullmatch(doc["credential"]), 409, CHANGED)
        self.record = doc

    def _save(self, **changes):
        private_directory(self.path.parent)
        check_record(self.path)
        self.record.update(changes)
        write_json(self.path, self.record)

    def _profile(self):
        profile = Profile()
        if self.record:
            require(self.record["pin"] == profile.pin and self.record["port"] == profile.port
                    and self.record["issuer"] == profile.issuer, 409, CHANGED)
            if "id" in self.record:
                require(self.record["origin"] == self._origin(profile, self.record["id"]), 409, CHANGED)
        return profile

    @staticmethod
    def _origin(profile, key):
        return "https://pc-" + key.replace("-", "") + "." + profile.zone

    def policy(self):
        doc = self.record
        if not doc:
            return Policy.load()
        binding = fingerprint([doc["pin"], doc["request"], doc.get("id"), doc.get("binding_version")])
        return Policy(fixed=doc.get("origin", ""), port=doc["port"], official_binding=binding)

    def summary(self, verified=False):
        doc = self.record
        state = doc["state"]
        if state in {"pending", "active", "provisioning"} and doc["expires_at"] <= time.time():
            state = "expired"
        out = {"state": state, "verified": verified, "issuer": doc["issuer"],
               "ready": state == "active" and bool(doc.get("credential")),
               "canRotate": state == "active" and doc.get("generation", 0) > 0}
        if state == "pending":
            out["code"] = digest("pair\0" + digest("Endpoint\0" + doc["proof"]))[:16].upper()
        if "operation_id" in doc:
            out["operation"] = doc["operation_id"]
        return out

    async def change(self, action, guard):
        doc = self.record
        profile = self._profile()
        require(Policy.load() == Policy(), 409, "请先停用原寻址服务")
        if action == "official-request":
            if not doc:
                self._save(version=1, owner=self.owner, pin=profile.pin, issuer=profile.issuer,
                           port=profile.port, proof=secret(), request=str(uuid4()), state="starting")
            require(doc["state"] in {"starting", "pending"}, 409, CHANGED)
            challenge = digest("Endpoint\0" + doc["proof"])
            result = await profile.call("POST", "requests", dict(operation_id=doc["request"],
                                        machine_id=fingerprint([self.owner, profile.issuer]), challenge=challenge))
            require(result.get("operation_id") == doc["request"] and _number(result.get("expires_at"))
                    and result.get("code") == digest("pair\0" + challenge)[:16].upper(), 409, CHANGED)
            guard()
            self._save(state="pending", expires_at=result["expires_at"])
            return

        require(doc, 409, "请先申请托管入口")
        auth = "Endpoint " + doc["proof"]
        path = "requests/" + doc["request"]
        if action == "official-release":
            if "id" in doc:
                result = await profile.call("DELETE", "endpoints/" + doc["id"],
                    dict(operation_id=doc["request"], binding_version=doc["binding_version"]), authorization=auth)
                require(result.get("id") == doc["id"] and result.get("retired") is True
                        and result.get("binding_version") == doc["binding_version"], 409, CHANGED)
            else:
                result = await profile.call("DELETE", path, authorization=auth,
                                            missing=doc["state"] == "starting" or self.summary()["state"] == "expired")
                require(result.get("cancelled") is True, 409, CHANGED)
            guard()
            self.path.unlink()
            sync_dir(self.path.parent)
            self.record = {}
            return

        result = await profile.call("POST", path + "/resolve", authorization=auth, pending="id" not in doc)
        guard()
        state = result.get("state")
        if "id" not in doc and state in ("pending", "expired"):
            require(state == "expired" or _number(result.get("expires_at")), 409, CHANGED)
            self._save(state=state, expires_at=result.get("expires_at", 0))
            return
        keys = ("id", "operation_id", "connection_id", "binding_version", "origin")
        require(isinstance(state, str) and state in TERMINAL | {"provisioning", "active"}
                and all(_uuid(result.get(k)) for k in keys[:3])
                and result.get("origin") == self._origin(profile, result["id"])
                and _number(result.get("binding_version")) and _number(result.get("expires_at"))
                and _number(result.get("generation"), doc.get("generation", 0))
                and ("id" not in doc or all(doc[k] == result[k] for k in keys)), 409, CHANGED)
        generation = result["generation"]
        if state != "active" or generation != doc.get("generation"):
            doc.pop("credential", None)
        self._save(**{k: result[k] for k in (*keys, "state", "generation", "expires_at")})
        if state != "active" or action == "official-refresh":
            return
        if action == "official-activate" and generation:
            require(doc.get("credential"), 409, "凭据未能保存，请主动轮换后再连接")
            return
        require((action == "official-rotate") == bool(generation), 409, CHANGED)
        if "credential" in doc:
            # A lost rotation response must never restore the superseded token.
            doc.pop("credential")
            self._save()
        issued = await profile.call("POST", "endpoints/" + doc["id"] + "/credentials",
                    dict(operation_id=str(uuid4()), binding_version=doc["binding_version"],
                         expected_generation=generation), authorization=auth)
        guard()
        require(issued.get("id") == doc["id"] and issued.get("binding_version") == doc["binding_version"]
                and issued.get("generation") == generation + 1 and isinstance(issued.get("credential"), str)
                and TOKEN.fullmatch(issued["credential"]), 409, CHANGED)
        self._save(credential=issued["credential"], generation=generation + 1)

    def connector(self, policy):
        require(self.record and self.summary()["ready"] and policy == self.policy()
                and Policy.load() == Policy(), 409, "请先核对并激活托管入口")
        return OfficialEndpoint(policy, self._profile(), self.record, self._inactive)

    def _inactive(self):
        check_record(self.path)
        if read_json(self.path) == self.record:
            self.record.pop("credential", None)
            self._save(state="inactive")


class OfficialEndpoint(FixedEndpoint):
    """Simulated provider lease. The isolated gateway must still pass its HTTPS challenge."""
    def __init__(self, policy, profile, doc, inactive):
        super().__init__(policy)
        self.profile = profile
        self.inactive = inactive
        self.lease_path = "endpoints/" + doc["id"] + "/lease"
        self.binding = {k: doc[k] for k in ("id", "origin", "generation", "binding_version")}
        self.authorization = "Connector " + doc["credential"]
        self.instance = secret()
        self.until = doc["expires_at"]
        self.deadline = 0

    def _verification_client(self):
        return self.profile.client()

    async def _lease(self, action):
        start = time.monotonic()
        try:
            result = await self.profile.call("POST", self.lease_path,
                        dict(action=action, instance=self.instance, generation=self.binding["generation"],
                             binding_version=self.binding["binding_version"]), authorization=self.authorization)
        except HTTPException as exc:
            if exc.status_code == 410 and action != "release":
                self.inactive()
            raise
        seconds = result.get("lease_seconds")
        require(all(result.get(k) == v for k, v in self.binding.items())
                and _number(seconds, 9) and seconds <= 60, 409, CHANGED)
        self.deadline = start + seconds - 1

    async def _heartbeat(self):
        while self.live():
            await asyncio.sleep(4)
            if self.live():
                try:
                    await self._lease("renew")
                except HTTPException:
                    return

    def live(self):
        return bool(super().live() and self.stream and not self.stream.done()
                    and time.monotonic() < self.deadline and time.time() < self.until)

    async def start(self, sock, update):
        update("connect", 0)
        tls = await super().start(sock, update)
        await self._lease("attach")
        self.stream = asyncio.create_task(self._heartbeat())
        return tls

    async def verify(self):
        try:
            await super().verify()
        except HTTPException:
            raise HTTPException(503, "托管地址未通过本机网关验证，请检查测试代理和授权") from None

    async def close(self):
        if self.stream:
            self.stream.cancel()
        await super().close()
        if self.deadline:
            try:
                await self._lease("release")
            except HTTPException:
                pass  # The short lease also expires after an unclean shutdown.
