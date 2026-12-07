"""Read-only skill discovery for server-configured Job Protocol targets."""
import asyncio
import time
from urllib.parse import urlsplit

from fastmcp.resources import Resource
from fastmcp.server.providers import Provider

from ..mcp.personal_binding import is_personal
from .desktop_config import remote_url

class JobSkillResources(Provider):
    def __init__(self, protocol, host, client):
        super().__init__()
        self.protocol = protocol
        self.client = client
        self.port = urlsplit("//" + host).port
        self.lock = asyncio.Lock()
        self.snapshot = None
        self.expires = 0.0

    async def _probe(self, target):
        try:
            async with asyncio.timeout(2), self.client(target, timeout=2) as client:
                return await client.list_resources()
        except Exception:
            return ()

    async def _discover(self):
        targets = {
            name: target for name, target in self.protocol.configured_entries().items()
            if not name.startswith(("$", "plugin-")) and name.lower() != "job-protocol-mcp"
            and isinstance(target, dict) and target.get("enabled", True) is not False
            and target.get("invocation_mode") == "async" and not target.get("file_transfer")
            and target.get("transport", "streamable-http") == "streamable-http"
            and remote_url(target.get("url", ""), allow_loopback=True)
            and not target.get("dynamic_headers") and not is_personal(target)
            and not (urlsplit(target["url"]).port == self.port
                     and urlsplit(target["url"]).hostname in {"localhost", "127.0.0.1", "::1"})
        }
        async with self.lock:
            if self.snapshot != targets or time.monotonic() >= self.expires:
                groups = await asyncio.gather(*(self._probe(target) for target in targets.values()))
                resources = {}
                for target, group in zip(targets.values(), groups):
                    for item in group:
                        uri = str(item.uri)
                        if uri.startswith("skill://") and uri.endswith("/SKILL.md"):
                            resources.setdefault(uri, self._resource(target, item, uri))
                self.resources = resources
                self.snapshot = targets
                self.expires = time.monotonic() + 30
            return self.resources

    def _resource(self, target, item, uri):
        async def read() -> str:
            try:
                async with asyncio.timeout(10), self.client(target, timeout=10) as client:
                    contents = await client.read_resource(uri)
            except Exception:
                raise ValueError("下游技能暂不可读取") from None
            texts = [part.text for part in contents if getattr(part, "text", None)]
            if not texts:
                raise ValueError("下游技能未返回 Markdown 文本")
            return "\n".join(texts)

        return Resource.from_function(read, uri=uri, name=item.name,
                                      description=item.description, mime_type="text/markdown")

    async def _list_resources(self):
        return list((await self._discover()).values())

    async def _get_resource(self, uri, version=None):
        return (await self._discover()).get(str(uri)) if str(uri).startswith("skill://") else None
