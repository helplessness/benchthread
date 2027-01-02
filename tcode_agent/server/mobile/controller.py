"""Native-only controls. Constructing this object opens no port and reads no user data."""
from __future__ import annotations

import asyncio
import socket
import time
from pathlib import Path

from fastapi import HTTPException

from .access import LEVELS, Bindings, Options, Selection, require


# A newly registered hostname can take several minutes to resolve.
# Reply to the desktop early and keep waiting on the same connector.
_START_WAIT = 1.0


class _Channel:
    def __init__(self, control, user, channel, writes, on_commit):
        self.control = control
        self.user = user
        self.channel = channel
        self.writes = writes
        self.on_commit = on_commit
        self.mutex = asyncio.Lock()
        self.gateway = self.server = None
        self.starting = self.tunnel = None
        self.progress = self.problem = None
        self.suspended = False
        self.locked = True
        self.guard_epoch = 0
        self.config_revision = 0
        self.retry = None
        self.restoring = False
        self.delay = 2
        self.policy = None

    def _route(self):
        if self.policy is None:
            self.policy = self._enrollment().policy()
        return self.policy

    def _enrollment(self):
        from .official import Enrollment
        return Enrollment(self.control, self.user)

    async def _configure_official(self, action, data):
        require(self.channel == "quick" and data.get("unlocked") is True
                and set(data) <= {"channel", "action", "unlocked", "configRevision"}, 403)
        async with self.mutex:
            epoch = self.guard_epoch
            def guard():
                require(epoch == self.guard_epoch and data.get("configRevision") == self.config_revision,
                        409, "配置或电脑状态已变化，请核对后重试")

            guard()
            require(not (self.starting or self.gateway or self.restoring or self.retry or self._apps().grants),
                    409, "请先关闭远程访问并解绑，原会话和任务会保留")
            enrollment = self._enrollment()
            require(self._route() == enrollment.policy() and self._route().mode in ("independent", "official"),
                    409, "请先停用原寻址服务并核对当前配置")
            try:
                await enrollment.change(action, guard)
                self.problem = None
            finally:
                # An interrupted response can already have a durable pending request.
                # Never open a temporary tunnel as a fallback in that case.
                self.policy = None
                self.config_revision += 1
            return self.status()

    def _apps(self):
        from .paired import PairedApps
        return PairedApps(self.control.directory, self.principal())

    def _can_restore(self):
        if self._route().official_binding and not self._enrollment().summary()["ready"]:
            self.problem = "托管授权不可用，请关闭访问并刷新开通状态"
            self.restoring = False
            return False
        return True

    def _retry(self):
        if self.retry or not self.restoring or self.locked or self.suspended:
            return
        async def run():
            async with self.mutex:
                self.retry = None
                if self.restoring and not (self.gateway or self.starting or self.locked or self.suspended):
                    self.restore()
        loop = asyncio.get_running_loop()
        self.retry = loop.call_later(self.delay, lambda: asyncio.create_task(run()))
        self.delay = min(60, self.delay * 2)

    def restore(self):
        """Native startup only. No QR and no extra rights on a recovered grant."""
        from .workspace import DesktopReader
        if self.gateway or self.starting or self.channel != "quick" or self.suspended or self.locked:
            return
        self.restoring = bool(self._apps().grants)
        if not self.restoring or not self._can_restore():
            return
        self.problem = None
        self.progress = dict(phase="prepare", percent=0)
        self.starting = asyncio.create_task(self._start_quick(DesktopReader(self.control, self.user), None, self.guard_epoch))
        self.starting.add_done_callback(self._finished_start)

    def _cancel_start(self):
        if self.starting and not self.starting.done() and not self.starting.cancelling():
            self.starting.cancel()

    def _finished_start(self, task):
        if self.starting is not task:
            return
        self.starting = self.progress = None
        if task.cancelled():
            return
        error = task.exception()
        if isinstance(error, HTTPException):
            self.problem = error.detail
            if error.status_code == 429:
                self.delay = max(300, self.delay)
        elif error is not None:
            self.problem = "开启远程访问失败，请检查网络后重试"
        if error and self.restoring and self._can_restore():
            self._retry()

    async def shutdown(self, *, retain=True):
        self._cancel_start()
        async with self.mutex:
            await self._stop(retain=retain)

    async def _stop(self, *, retain):
        self.restoring = False
        if self.retry is not None:
            self.retry.cancel()
            self.retry = None
        if task := self.starting:
            self._cancel_start()
            await asyncio.gather(task, return_exceptions=True)
            self._finished_start(task)
        gateway, server, tunnel = self.gateway, self.server, self.tunnel
        self.gateway = self.server = self.tunnel = None
        self.problem = None
        if not gateway and not retain and self.channel == "quick":
            self._apps().forget()
        if gateway:
            try:
                async with gateway.writes:
                    gateway.bindings.close(retain=retain)
            finally:
                try:
                    if gateway.routes:
                        await gateway.routes.stop()
                    await gateway.disconnect(code=1012 if retain else 4401)
                    if gateway.actions is not None:
                        await gateway.actions.close()
                finally:
                    try:
                        if tunnel:
                            await tunnel.close()
                    finally:
                        if server:
                            await server.shutdown()

    async def _power(self, data):
        self.guard_epoch += 1
        self.locked = data.get("unlocked") is not True
        self.suspended = data.get("suspended") is not False
        if self.locked or self.suspended:
            self._cancel_start()
        gateway = self.gateway
        if gateway:
            gateway.bindings.lock(self.locked or self.suspended)
            async with gateway.writes:
                gateway.suspended = self.suspended
                if self.suspended:
                    gateway.keep_awake = False
            if self.suspended:
                await gateway.disconnect(code=1012, reason="host-suspended")
                if gateway.actions:
                    await gateway.actions.close()
        elif self.restoring and not (self.locked or self.suspended):
            self._retry()

    def principal(self):
        return dict(channel=self.channel, user=self.user.user_id, tenant=self.user.tenant_id,
                    instance=self.control.state["instance_id"], cycle=self.control.state["cycle"],
                    **({"route": self._route().binding} if self.channel == "quick" else {}))

    async def start(self, reader, data, epoch):
        from .._shared import frontend_dist
        from .gateway import Gateway, phone_assets
        from .listener import lan_address, reserve_port, start_listener, tls_identity

        require(self.gateway is None, 409, "局域网访问已经开启")
        address, port = data["address"], data["port"]
        host, origin = await asyncio.wait_for(
            asyncio.to_thread(lan_address, address, data.get("hostname", ""), port), timeout=6)
        tls, identity, until = await asyncio.to_thread(
            tls_identity, host, Path(data["chain"]), Path(data["key"]),
            excluded=(self.control.root, self.control.directory.parent, self.control.registry))
        files = await asyncio.to_thread(phone_assets, frontend_dist)
        require(epoch == self.guard_epoch and reader.available(), 409, "电脑状态有变化，请重新开启")
        owner = dict(self.principal(), origin=origin, identity=identity)
        existing, devices = Bindings.retained(self.control.directory, self.principal())
        if devices:
            require(existing == owner, 409, "访问地址或证书身份已变更，请先移除原配对，再重新开启")
            require(data.get("restore") == sorted(d.id for d in devices), 409, "请先核对要恢复的手机")
        else:
            require(not data.get("restore"), 409, "设备授权已更新，请重新检查")
            require(data.get("selection"), 400, "请先选择允许查看的本机会话")
            await reader.resolve(Selection(**data["selection"]))
            require(epoch == self.guard_epoch and reader.available(), 409, "电脑状态有变化，请重新开启")
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            # A stopped listener may still have TLS peers in TIME_WAIT. Do not enable
            # SO_REUSEPORT or share with another live listener.
            reserve_port(sock)
            try:
                sock.bind((address, port))
            except OSError:
                raise HTTPException(409, "地址不可用或端口已被占用，请更换后再试") from None
            gateway = Gateway(Bindings(self.control.directory, owner), reader, files,
                              expires=until, writes=self.writes)
            gateway.on_commit = self.on_commit
            server = await start_listener(gateway, sock, tls)
        except BaseException:
            sock.close()
            raise
        self.gateway, self.server = gateway, server
        if epoch != self.guard_epoch or not reader.available():
            await self._stop(retain=False)
            raise HTTPException(409, "电脑状态有变化，请重新开启")

    async def _lost(self, tunnel):
        async with self.mutex:
            if self.tunnel is tunnel:
                await self._stop(retain=True)
                if self._apps().grants:
                    if not self._can_restore():
                        return
                    self.restoring = True
                    self.problem = "正在恢复手机连接"
                    self._retry()
                else:
                    self.problem = ("托管通道已断开，请刷新开通状态" if self._route().official_binding
                                    else "临时通道已断开，请重新开启并扫码")

    async def _start_quick(self, reader, selection, epoch):
        from .._shared import frontend_dist
        from .gateway import Gateway, phone_assets
        from .listener import start_listener
        from .quick import QuickTunnel
        from .routes import Discovery, FixedEndpoint

        def update(phase, percent):
            self.progress = dict(phase=phase, percent=percent)

        if selection:
            await reader.resolve(selection)
        files = await asyncio.to_thread(phone_assets, frontend_dist)
        require(epoch == self.guard_epoch and reader.available(), 409, "电脑状态有变化，请重新开启")
        policy = self._route()
        if policy.official_binding:
            tunnel = self._enrollment().connector(policy)
        else:
            tunnel = FixedEndpoint(policy) if policy.fixed else QuickTunnel()
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        gateway = server = None
        try:
            tls, identity, until = await tunnel.start(sock, update)
            owner = dict(self.principal(), origin=tunnel.url, identity=identity)
            gateway = Gateway(Bindings(self.control.directory, owner), reader, files, expires=until,
                              writes=self.writes, tunnel=tunnel)
            gateway.on_commit = self.on_commit
            server = await start_listener(gateway, sock, tls)
            update("verify", 0)
            await tunnel.verify()
            if selection:
                await reader.resolve(selection)
            else:
                require(gateway.bindings.apps.grants, 410, "原配对已结束")
            require(epoch == self.guard_epoch and reader.available() and tunnel.live(),
                    409, "电脑或网络状态有变化，请重新开启")
            tunnel.challenge = None
        except BaseException:
            if gateway:
                gateway.bindings.close(retain=True)
            try:
                await tunnel.close()
            finally:
                if server:
                    await server.shutdown()
                else:
                    sock.close()
            raise
        self.gateway, self.server, self.tunnel = gateway, server, tunnel
        self.delay = 2
        gateway.routes = Discovery(policy, gateway)
        gateway.routes.start()
        if tunnel.stream:
            tunnel.stream.add_done_callback(
                lambda _: asyncio.create_task(self._lost(tunnel)) if self.tunnel is tunnel else None)

    def status(self, *, remove=None):
        if not self.gateway:
            if self.channel == "quick":
                apps = self._apps()
                if remove:
                    apps.forget(remove)
                devices = [dict(item[0].summary(), remembered=True, session=item[1].session)
                           for item in apps.grants.values()]
                return dict(enabled=False, devices=devices, pending=None, progress=self.progress, problem=self.problem,
                            recovering=bool(self.restoring and devices))
            owner, devices = Bindings.retained(self.control.directory, self.principal(), remove=remove)
            return dict(enabled=False, devices=[d.summary() for d in devices], pending=None,
                        origin=owner["origin"] if owner else None)
        auth = self.gateway.bindings
        expired = time.time() >= self.gateway.expires
        info = auth.info()
        for item in info["devices"]:
            if selected := self.gateway.selected.get(item["id"]):
                item["session"] = selected.selection.session
                item["workspace"] = selected.selection.workspace
        if not info["devices"] or expired or self.suspended or not auth.enabled:
            self.gateway.keep_awake = False
        return dict(enabled=True, origin=auth.owner["origin"], **info, keepAwake=self.gateway.keep_awake,
                    paused=self.suspended or not auth.enabled or expired,
                    connected=list(self.gateway.connections))

    async def act(self, context, data):
        require(context.user_id == self.user.user_id and context.tenant_id == self.user.tenant_id)
        require(isinstance(data, dict), 400)
        action = data.get("action")
        access = data.get("access", "view")
        require(access in LEVELS, 400, "请选择手机权限")
        try:
            options = Options(**data.get("options", {})).validate(access)
        except TypeError:
            raise HTTPException(400, "请核对授权范围") from None
        if action == "power":
            await self._power(data)
            return {}
        if action == "route-cancel" and self.channel == "quick":
            # This can arrive while a directory probe holds the configuration lock.
            self.config_revision += 1
            return {}
        if isinstance(action, str) and action.startswith("official-"):
            from .official import ACTIONS
            require(action in ACTIONS, 400)
            return await self._configure_official(action, data)
        if action in ("route-check", "route-save"):
            require(self.channel == "quick" and data.get("unlocked") is True, 403)
            revision = data.get("configRevision", self.config_revision)
            async with self.mutex:
                require(revision == self.config_revision, 409, "配置已取消或变更，请核对当前设置")
                route, epoch = self._route(), self.guard_epoch
                require(not route.official_binding, 409, "请先解除托管入口绑定")
                save = action == "route-save"
                if save:
                    require(not (self.starting or self.gateway or self.restoring or self.retry or self._apps().grants),
                            409, "切换前请先关闭远程访问并解绑，原会话和任务会保留")
                candidate = route.candidate(data) if "mode" in data else route
                if candidate.directory or not save:
                    apps = self._apps()
                    expected = apps.fingerprint if apps.private and candidate.binding == route.binding else None
                    candidate = await candidate.checked(expected)
                require(epoch == self.guard_epoch, 409, "电脑状态有变化，请重新检查")
                require(revision == self.config_revision, 409, "配置已取消或变更，请核对当前设置")
                if save:
                    require("mode" in data, 400)
                    candidate.install(route)
                    self.policy = candidate
                    self.config_revision += 1
                return self.status()
        if self.starting:
            if action == "stop" or (action == "remove" and self.restoring):
                self._cancel_start()
            elif action == "status":
                return self.status()
            elif action != "choices":
                raise HTTPException(409, "正在准备远程访问，请稍候")
        async with self.mutex:
            if action == "stop":
                await self._stop(retain=False)
                return self.status()
            if action == "status":
                return self.status()
            if action == "restore-apps":
                require(data.get("unlocked") is True and self.channel == "quick", 403)
                self.locked = False
                self.restore()
                return self.status()
            if action == "remove":
                if not self.gateway:
                    if self.starting or self.retry:
                        await self._stop(retain=True)
                    result = self.status(remove=data["id"])
                    if self.channel == "quick" and result["devices"]:
                        self.restore()
                        return self.status()
                    return result
                await self.gateway.remove(data["id"])
                return self.status()

            from .workspace import DesktopReader

            require(data.get("unlocked") is True and not (self.gateway and self.suspended), 403, "请先解锁电脑")
            epoch = self.guard_epoch
            reader = self.gateway.reader if self.gateway else DesktopReader(self.control, self.user)
            require(reader.available(), 503, "本机工作区暂不可用")
            if action == "choices":
                choices = await reader.choices()
                require(epoch == self.guard_epoch and reader.available(), 409)
                return dict(self.status(), choices=choices)
            if action == "start":
                self.suspended = False
                if self.channel == "quick":
                    require(not self.gateway, 409, "远程访问已经开启")
                    require(data.get("consent") is True and data.get("selection") and
                            set(data) <= {"action", "channel", "access", "consent", "selection", "unlocked", "options"},
                            400, "请在电脑上确认远程访问所选会话")
                    selection = Selection(**data["selection"])
                    self.problem = None
                    self.progress = dict(phase="prepare", percent=0)
                    task = self.starting = asyncio.create_task(self._start_quick(reader, selection, epoch))
                    task.add_done_callback(self._finished_start)
                    try:
                        done, _ = await asyncio.wait({task}, timeout=_START_WAIT)
                        if not done:
                            # Generate no invitation before the matching TLS
                            # origin responds. The original caller will
                            # recheck its identity and explicitly invite.
                            return self.status()
                        task.result()
                    except asyncio.CancelledError:
                        if asyncio.current_task().cancelling():
                            self._cancel_start()
                            raise
                        raise HTTPException(409, "已取消远程访问") from None
                    if epoch != self.guard_epoch or not self.tunnel.live():
                        await self._stop(retain=False)
                        raise HTTPException(409, "电脑状态有变化，请重新开启")
                    return self._offer(selection, access, options)
                await self.start(reader, data, epoch)
                if data.get("restore"):
                    return self.status()
                # A QR is harmless until a fresh, explicit approval on the computer.
                return self._offer(Selection(**data["selection"]), access, options)

            require(self.gateway is not None, 409, "请先在电脑上开启访问")
            self.gateway.ready()
            auth = self.gateway.bindings
            if action == "awake":
                require(type(data.get("enabled")) is bool, 400)
                auth.prune()
                require(not data["enabled"] or auth.devices, 409, "请先连接手机")
                self.gateway.keep_awake = data["enabled"]
                return self.status()
            if action == "invite":
                selection = Selection(**data["selection"])
                await reader.resolve(selection)
                require(epoch == self.guard_epoch, 409)
                return self._offer(selection, access, options)
            if action == "decide":
                require(type(data["approve"]) is bool, 400)
                if data["approve"]:
                    invite = auth._pending()
                    await reader.resolve(invite.selection)
                    require(auth.invite is invite and epoch == self.guard_epoch, 409)
                auth.decide(data["id"], data["approve"], access, options, remember=data.get("remember", False))
                return self.status()
            raise HTTPException(400, "未知的移动访问操作")

    def _offer(self, selection, access, options):
        auth = self.gateway.bindings
        auth.lock(False)
        token = auth.offer(selection, access, options)
        return dict(self.status(), invitation=auth.owner["origin"] + "/#invite=" + token)


class PhoneAccess(_Channel):
    """Independent bindings and lifetimes, one underlying desktop and write coordinator."""
    def __init__(self, control, user):
        from .gateway import MobileWrites

        self.change = 0
        writes = MobileWrites()
        super().__init__(control, user, "lan", writes, self.changed)
        self.quick = _Channel(control, user, "quick", writes, self.changed)

    def changed(self):
        # Invalidation hint only. Neither a session id nor an access decision.
        self.change += 1

    async def shutdown(self, *, retain=True):
        try:
            await self.quick.shutdown(retain=retain)
        finally:
            await super().shutdown(retain=retain)

    async def act(self, context, data):
        require(isinstance(data, dict), 400)
        channel = data.get("channel", "lan")
        require(channel in ("quick", "lan"), 400, "请选择连接方式")
        if data.get("action") == "power":
            await asyncio.gather(super().act(context, data), self.quick.act(context, data))
            return {}
        result = await (self.quick if channel == "quick" else super()).act(context, data)
        if channel == "quick":
            from .official import Profile
            route = self.quick._route()
            result.update(fixed=route.fixed, directory=route.directory, routeMode=route.mode,
                          configRevision=self.quick.config_revision,
                          routeExternal=bool((route.fixed or route.directory_ca) and not route.official_binding))
            if route.official_binding:
                result["official"] = self.quick._enrollment().summary(
                    verified=bool(self.quick.gateway and self.quick.tunnel.live()))
            elif route.mode == "independent" and Profile.present():
                result["officialAvailable"] = True
            if self.quick.gateway and self.quick.gateway.routes:
                result["problem"] = result.get("problem") or self.quick.gateway.routes.problem
        return dict(result, channel=channel,
                    change=self.change,
                    activeChannels=[c.channel for c in (self.quick, self) if c.gateway or c.starting])
