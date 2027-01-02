"""Interactive local operator for the same single-user mobile gateway as Electron."""
from __future__ import annotations

import argparse
import asyncio
import os
import secrets
import shutil
import sys
import threading
import unicodedata
from contextlib import contextmanager
from uuid import uuid4

from fastapi import HTTPException

from ...maintenance import runtime as maintenance
from .access import LEVELS, SCOPES, require

ACCESS = dict(zip(LEVELS, ("仅查看", "对话", "对话与继续任务", "使用智能体")))
SCOPE = dict(zip(SCOPES, ("当前会话", "当前工作区", "全部本机工作区")))
_MENU = "  p 配对  ·  l 会话  ·  n 新建  ·  d 设备  ·  r 移除  ·  c 恢复  ·  s 关闭访问  ·  q 退出"


def label(value):
    # Session names can contain terminal control sequences or bidi overrides.
    return "".join(c for c in str(value) if c.isprintable() and unicodedata.category(c) != "Cf")[:100]


def qr_lines(url):
    import segno
    matrix = list(segno.make_qr(url, error="m").matrix_iter(border=4))
    blank = (0,) * len(matrix)
    return ["".join(" ▄▀█"[a*2+b] for a, b in zip(top, bottom))
            for top, bottom in zip(matrix[::2], matrix[1::2] + [blank])]


@contextmanager
def show_qr(url):
    # Keep the token out of logs, redirected output, command lines and files.
    lines = qr_lines(url)
    columns, rows = shutil.get_terminal_size((80, 40))
    require(columns > len(lines[0]) and rows >= len(lines)+3, 409,
            f"请将终端至少拉到 {len(lines[0])+1} 列、{len(lines)+3} 行后重新配对")
    print("\033[?1049h\033[2J\033[H手机扫码连接 · 两分钟内有效 · 回车取消")
    try:
        for line in lines:
            print("\033[30;107m" + line + "\033[0m")
        print("等待手机扫码…", flush=True)
        yield
    finally:
        print("\033[0m\033[2J\033[?1049l", end="", flush=True)


class Console:
    """Only a local foreground TTY can invite or approve. EOF closes this host."""

    def __init__(self, lan=None):
        self.lan = lan
        self.channel = "lan" if lan else "quick"
        self.lines = asyncio.Queue()
        self.connected = True

    def _read(self, loop, owner):
        # A dedicated daemon keeps Windows console input off the event loop
        # and cannot hold up shutdown on SIGTERM or a lost SSH connection.
        try:
            # Don't leave a buffered sys.stdin lock held during interpreter exit.
            pending = b""
            while block := os.read(sys.stdin.fileno(), 4096):
                pending += block
                while b"\n" in pending:
                    line, pending = pending.split(b"\n", 1)
                    loop.call_soon_threadsafe(self.lines.put_nowait,
                                              line.decode(sys.stdin.encoding or "utf-8", "replace").strip())
                if len(pending) > 4096:
                    return
        except OSError:
            pass
        finally:
            self.connected = False
            if not loop.is_closed():
                loop.call_soon_threadsafe(owner.cancel)

    def foreground(self):
        if not self.connected or not sys.stdin.isatty() or not sys.stdout.isatty():
            return False
        try:
            return os.name == "nt" or os.tcgetpgrp(sys.stdin.fileno()) == os.getpgrp()
        except OSError:
            return False

    async def ask(self, prompt):
        print(prompt, end="", flush=True)
        return await self.lines.get()

    async def call(self, action, **kwargs):
        require(self.foreground(), 403, "请在本机前台终端操作")
        user = self.control.user
        return await self.control.act(user, dict(action=action, channel=self.channel, unlocked=True, **kwargs))

    async def status(self):
        return await self.call("status")

    async def show_sessions(self):
        choices = (await self.call("choices"))["choices"]
        for i, item in enumerate(choices, 1):
            print(f"  {i}. {label(item['workspace_name'])} / {label(item['title'])}")
        if not choices:
            print("还没有可配对的本机会话，按 n 创建一个独立工作区和会话。")
        return choices

    async def new(self):
        from ...session.manager import SessionManager
        from .. import workdirs
        from ..state import ServerState
        name = await self.ask("新建本机工作区名称（留空取消） › ")
        if not name:
            return
        require(len(name) <= 100 and name == label(name) and all(
            c.isalnum() or c in " _-（）()" for c in name), 400, "请使用中英文、数字、空格或短横线")
        user = self.control.user
        actor = dict(tenant_id=user.tenant_id, user_id=user.user_id)
        row = await asyncio.to_thread(workdirs.create_user_workdir, ServerState.get_workdir(), name, **actor)
        await SessionManager.create(str(uuid4()), title="新会话", workdir=row["path"],
                                    workspace_id=row["workspace_id"], agent_name="build", **actor)
        print("已创建本机工作区和会话，未授权任何手机。")

    async def devices(self, status=None):
        data = status or await self.status()
        entries = data["devices"]
        print("移动访问" + ("已开启" if data["enabled"] else "准备中" if data.get("progress") else "已关闭"))
        if data.get("problem"):
            print(label(data["problem"]))
        for i, d in enumerate(entries, 1):
            remembered = " · 已记住" if d.get("remembered") else ""
            connected = " · 在线" if d["id"] in data.get("connected", []) else ""
            flags = (" · 可审批" if d["options"]["approvals"] else "") + (
                " · 可删除会话" if d["options"].get("delete_sessions") else "")
            print(f"  {i}. {label(d['name'])} · {d['id'][-6:]} · {ACCESS[d['access']]} · "
                  f"{SCOPE[d['options']['scope']]}{flags}{connected}{remembered}")
        if not entries:
            print("暂无授权设备")
        return entries

    async def remove(self):
        entries = await self.devices()
        if entries:
            chosen = await self.ask("输入要移除的设备编号，留空取消 › ")
            if not chosen:
                return
            d = choose(entries, chosen)
            if await self.ask(f"移除 {label(d['name'])}（{d['id'][-6:]}）并断开连接？[y/N] ") == "y":
                await self.call("remove", id=d["id"])
                print("已移除设备")

    async def permissions(self):
        s = await self.ask("范围  1 当前会话  2 当前工作区  3 全部本机工作区 [1] › ")
        scope = choose(SCOPES, s or "1")
        a = await self.ask("权限  1 仅查看  2 对话  3 继续任务  4 使用智能体 [1] › ")
        access = choose(LEVELS, a or "1")
        options = {"scope": scope}
        if access == "agent":
            print("允许调用已配置的模型和工具，可能产生费用。无桌面模式不授权电脑控制。")
            options["approvals"] = await self.ask("允许在这台手机审批操作？[y/N] ") == "y"
            options["delete_sessions"] = await self.ask("允许删除会话（逐次确认）？[y/N] ") == "y"
        return dict(access=access, options=options)

    async def _until(self, status, predicate, pause=0.75):
        while not predicate(status):
            try:
                await asyncio.wait_for(self.lines.get(), pause)
                return None
            except asyncio.TimeoutError:
                status = await self.status()
        return status

    async def _confirm(self, offer, permission):
        """Return true only to request a new invitation on the existing verified connector."""
        pending = offer["pending"]
        try:
            with show_qr(offer["invitation"]):
                claimed = await self._until(offer, lambda s: not s.get("pending") or s["pending"]["code"])
            if not claimed:
                return
            pending = claimed.get("pending")
            if not pending:
                if not claimed.get("enabled") or claimed.get("paused"):
                    print("移动访问已中断，请检查连接后重新配对。")
                    return
                try:
                    answer = await asyncio.wait_for(
                        self.ask("二维码已过期。90 秒内输入 y 可沿用当前地址生成新码 [y/N] › "), 90)
                except asyncio.TimeoutError:
                    print("已结束本次配对。")
                    return
                return answer.lower() == "y"
            print(f"请求连接 · {label(pending['name'])} · {SCOPE[pending['options']['scope']]} · "
                  f"{ACCESS[pending['access']]}")
            print("请核对手机上的六位数字。只批准手中的设备。")
            code = await self.ask("输入手机上的六位数字确认，留空拒绝 › ")
            if not secrets.compare_digest(code.encode(), pending["code"].encode()):
                print("已拒绝本次配对")
                return
            remember = pending["android"] and await self.ask("记住这台手机 30 天？[y/N] ") == "y"
            approved = await self.call("decide", id=pending["id"], approve=True, remember=remember, **permission)
            print("已批准，等待手机完成连接。回车取消。", flush=True)
            result = await self._until(approved, lambda s: not s.get("pending"), pause=0.4)
            if not result:
                return
            before = {d["id"] for d in approved["devices"]}
            require(any(d["id"] not in before for d in result["devices"]), 410, "连接未完成，请重新配对")
            pending = None
            print("手机已连接。按 d 查看设备。")
        finally:
            if pending and self.foreground():
                # A just-scanned code might have changed its handle. Only the
                # operator can create an invitation in this single console.
                active = (await self.status()).get("pending")
                if active:
                    await self.call("decide", id=active["id"], approve=False)

    async def pair(self):
        sessions = await self.show_sessions()
        if not sessions:
            return
        chosen = await self.ask("授权会话编号，留空取消 › ")
        if not chosen:
            return
        item = choose(sessions, chosen)
        permission = await self.permissions()
        selection = {k: item[k] for k in ("workspace", "generation", "session", "created")}
        print(f"{label(item['workspace_name'])} / {label(item['title'])} · "
              f"{SCOPE[permission['options']['scope']]} · {ACCESS[permission['access']]}")
        status = await self.status()
        opened = not (status["enabled"] or status.get("progress") or status["devices"])
        if self.lan:
            print("局域网仅支持手机浏览器。Android App 请使用远程访问。")
        elif status.get("fixed"):
            print("自建网关 · " + status["fixed"])
        else:
            print("快速通道会经 Cloudflare 转发会话及文件。请确认适合当前数据。")
            if status.get("directory"):
                print("只向已配置的寻址服务发布临时地址。")
        if await self.ask("开启配对？[y/N] ") != "y":
            return
        try:
            if not (status["enabled"] or status.get("progress")):
                require(not status["devices"], 409, "存在已记住的手机，请先输入 c 恢复或 r 移除")
                status = await self.call("start", selection=selection, **permission,
                                         **(self.lan or {"consent": True}))
            if status.get("progress"):
                print("正在核实 HTTPS 入口，新地址可能需要几分钟。按回车取消…", flush=True)
                status = await self._until(status, lambda s: not s.get("progress"), 1)
                if not status:
                    return
            require(status.get("enabled"), 503, status.get("problem") or "移动入口暂不可用")
            if "invitation" not in status:
                status = await self.call("invite", selection=selection, **permission)
            while await self._confirm(status, permission):
                status = await self.call("invite", selection=selection, **permission)
        finally:
            if opened and self.foreground():
                status = await self.status()
                if not status.get("devices") and not (status.get("pending") or {}).get("approved"):
                    await self.call("stop")

    async def restore(self):
        status = await self.status()
        require(not status["enabled"] and not status.get("progress") and status["devices"],
                409, "没有可恢复的离线设备")
        await self.devices(status)
        if await self.ask("用原权限恢复以上手机连接？[y/N] ") == "y":
            if self.lan:
                await self.call("start", restore=sorted(d["id"] for d in status["devices"]), **self.lan)
            else:
                await self.call("restore-apps")
            print("正在恢复，按 d 查看设备")

    async def stop(self):
        if await self.ask("关闭此入口并撤销其全部手机授权？[y/N] ") == "y":
            await self.call("stop")
            print("已关闭访问并撤销此入口的授权。")

    async def __call__(self, control):
        self.control = control
        loop = asyncio.get_running_loop()
        threading.Thread(target=self._read, args=(loop, asyncio.current_task()), daemon=True).start()
        print("\nBenchThread · 手机连接  |  " + ("局域网" if self.lan else "远程访问"))
        print("请保持此终端运行。退出将断开访问并保留已记住的设备。")
        actions = dict(p=self.pair, l=self.show_sessions, n=self.new, d=self.devices,
                       r=self.remove, s=self.stop, c=self.restore)
        try:
            await self.call("power", suspended=False)
            if (await self.status())["devices"]:
                await self.devices()
                print("输入 c 可恢复已记住的设备，未自动开放网络。")
            while self.connected:
                print(_MENU)
                command = (await self.ask("手机连接 › ")).lower()
                if command == "q":
                    break
                if command in actions:
                    try:
                        await actions[command]()
                    except HTTPException as exc:
                        print(label(exc.detail))
                    except (ValueError, OSError, maintenance.Blocked):
                        print("暂时无法执行，请检查本机权限、地址与移动访问配置。")
        except asyncio.CancelledError:
            if self.connected:
                raise
        finally:
            self.connected = False


def choose(rows, value):
    require(value.isascii() and value.isdecimal() and len(value) <= 6 and 1 <= int(value) <= len(rows),
            400, "请输入列表里的编号")
    return rows[int(value)-1]


def main():
    """No daemon, browser login, injected owner or pre-approved mobile device."""
    from ..desktop_launcher import desktop_resource_root, serve

    parser = argparse.ArgumentParser(description="用当前用户的专用本机工作区连接手机", allow_abbrev=False)
    parser.add_argument("--runtime", required=True, help="独占的本机数据目录。首次使用请指定新空目录")
    parser.add_argument("--lan", metavar="IPv4", help="仅手机浏览器，使用专用 HTTPS 证书")
    parser.add_argument("--port", type=int, default=18443)
    parser.add_argument("--hostname", default="")
    parser.add_argument("--cert")
    parser.add_argument("--key")
    options = parser.parse_args()
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        parser.error("请直接在交互终端或 ssh -t 中运行，不要重定向配对码")
    if not options.lan and (options.cert or options.key or options.hostname or options.port != 18443):
        parser.error("证书、主机名和端口只适用于 --lan")
    if options.lan and not (options.cert and options.key):
        parser.error("局域网需要 --cert 和 --key 的绝对路径")
    try:
        import segno  # noqa: F401
    except ImportError:
        parser.error("请安装移动端依赖  python -m pip install '.[mobile]'")
    if os.environ.get("TCODE_ENTERPRISE_MODE") or os.environ.get("TCODE_SITE_ORIGIN"):
        parser.error("请在独立环境中启动，不能使用 Web 服务进程的身份或数据目录")
    if os.name == "posix":
        os.umask(0o077)
    lan = None
    if options.lan:
        lan = dict(address=options.lan, hostname=options.hostname, port=options.port,
                   chain=options.cert, key=options.key)
    try:
        root = maintenance.require_root(options.runtime)
        os.environ["TCODE_DESKTOP_RUNTIME"] = str(root)
        # Never read a site's local.env or an Electron startup credential.
        asyncio.run(serve(secrets.token_hex(32), desktop_resource_root(), root, console=Console(lan)))
    except (maintenance.Blocked, HTTPException) as exc:
        parser.exit(1, "无法打开本机工作区。请检查设备归属和占用状态  " +
                    label(getattr(exc, "detail", str(exc))) + "\n")
    except KeyboardInterrupt:
        pass
