"""Advertise the existing Android DNS-SD hint, never a credential or workspace."""
from __future__ import annotations

import asyncio
from contextlib import suppress
import ipaddress
import sys

from ..server_discovery import _LAB_NETWORKS

_SERVICE = "_bt-mobile._tcp"
_WARNING = "同网自动发现暂不可用，可在手机上更新地址"


class LocalDiscovery:
    """The optional LAN hint must never block verified HTTPS directory updates."""

    def __init__(self, route_id, host):
        self.name = "BenchThread-" + route_id
        self.host = host
        self.task = None
        self.problem = ""

    def start(self):
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._run())

    async def _run(self):
        try:
            if sys.platform == "darwin":
                await self._bonjour()
            else:
                await self._zeroconf()
        except Exception:
            # Discovery is optional on hosts without multicast. Publish no
            # guessed fallback. The next refresh will retry on a new network.
            self.problem = _WARNING

    async def _bonjour(self):
        process = await asyncio.create_subprocess_exec(
            "/usr/bin/dns-sd", "-R", self.name, _SERVICE, "local", "443", "host=" + self.host,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL, env={"PATH": "/usr/bin:/bin"})
        try:
            self.problem = ""
            await process.wait()
            self.problem = _WARNING
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), 2)
                except asyncio.TimeoutError:
                    with suppress(ProcessLookupError):
                        process.kill()
                    await process.wait()

    @staticmethod
    def _interfaces():
        from zeroconf import get_all_addresses
        return sorted(addr for addr in get_all_addresses()
                      if any(ipaddress.ip_address(addr) in net for net in _LAB_NETWORKS))

    async def _zeroconf(self):
        from zeroconf import IPVersion, ServiceInfo
        from zeroconf.asyncio import AsyncZeroconf

        addresses = await asyncio.to_thread(self._interfaces)
        if not addresses:
            self.problem = _WARNING
            return
        kind = _SERVICE + ".local."
        info = ServiceInfo(kind, self.name + "." + kind, parsed_addresses=addresses, port=443,
                           properties={"host": self.host}, server=self.name.lower() + ".local.")
        service = AsyncZeroconf(interfaces=addresses, ip_version=IPVersion.V4Only)
        try:
            await service.async_register_service(info)
            self.problem = ""
            while True:
                await asyncio.sleep(30)
                if addresses != await asyncio.to_thread(self._interfaces):
                    break
        finally:
            # async_close also unregisters our own records and sends goodbyes.
            await service.async_close()

    async def stop(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
