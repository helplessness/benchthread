"""Fetch a pinned Cloudflare release on first explicit use. Never run a PATH candidate."""
from __future__ import annotations

import asyncio
import hashlib
import io
import os
import platform
import stat
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx
from fastapi import HTTPException

from ...maintenance.paths import Blocked
from .host import paths, private_directory, private_file
from .access import require

# https://github.com/cloudflare/cloudflared/releases/tag/2026.12.2
# Digest the archive and its binary separately. Linux and Windows releases
# are single executables and have only one published size and digest.
VERSION = "2026.12.2"


@dataclass(frozen=True)
class Asset:
    name: str
    size: int
    sha256: str
    extracted_size: int = 0
    extracted_sha256: str = ""

    @property
    def cache_name(self):
        # Keep the historical macOS cache location intact.
        arch = self.name.removesuffix(".tgz").rsplit("-", 1)[1]
        return f"cloudflared-{VERSION}-{arch}"


_ASSETS = {
    ("Darwin", "amd64"): Asset("cloudflared-darwin-amd64.tgz", 22082726,
        "f64432dc7b116f78f70853900cc2bb2fd8bc2d9b38acd704b23dcdce2cacfa97", 42939504,
        "9baf2bba0c2d8e7cf4e78e7a452cd69a045d4c02d4b46e2267d2bb8e5230bbe7"),
    ("Darwin", "arm64"): Asset("cloudflared-darwin-arm64.tgz", 20120113,
        "9a01239dc2fbdb1af4b7ea7230db612069ae2e6a2ca4466ee70e18b04b7156e3", 39933952,
        "fc141a98e7ea45a691b9c5b72fde614b1e5f17bf4ae3e499084a8da6d6595082"),
    ("Linux", "amd64"): Asset("cloudflared-linux-amd64", 40733367,
        "758796d8fdea3c095a6899865e50a7a80b99d12d63a6e0e881ac14dcb1da51c2"),
    ("Linux", "arm64"): Asset("cloudflared-linux-arm64", 38129246,
        "4dcab96c353485a9b7f3919c2762f2875560553469460c821a696b6f16e2d947"),
    ("Windows", "386"): Asset("cloudflared-windows-386.exe", 38506120,
        "017709a6d7e6bebb1e6691a0e856002a78ba1431531a31495ce85a04c69305b1"),
    ("Windows", "amd64"): Asset("cloudflared-windows-amd64.exe", 56006800,
        "6957105acaf646bd45a85f651057bde93738a7124dc41d6324f8abfe530a7264"),
}


def asset_for(system, machine):
    arch = {"x86_64": "amd64", "x64": "amd64", "aarch64": "arm64",
            "i386": "386", "i686": "386", "x86": "386"}.get(machine.lower(), machine.lower())
    asset = _ASSETS.get((system, arch))
    require(asset, 409, "当前系统或处理器暂无已验证的快速通道组件，请使用自建 HTTPS 入口")
    return asset


_DOWNLOAD_HOSTS = {"github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com"}
_INVALID = "连接组件校验失败，请稍后重新开启"
_UNAVAILABLE = "下载连接组件失败，请检查能否访问 GitHub 后重试"


def _verify(path: Path, spec: Asset) -> bool:
    if not path.exists() and not path.is_symlink():
        return False
    info = path.lstat()
    require(private_file(path), 409, "连接组件目录需要检查，请清理该组件缓存后重试")
    return (info.st_size == (spec.extracted_size or spec.size)
            and (os.name == "nt" or bool(info.st_mode & stat.S_IXUSR))
            and hashlib.sha256(path.read_bytes()).hexdigest() == (spec.extracted_sha256 or spec.sha256))


def _install(path: Path, spec: Asset, content: bytes):
    require(len(content) == spec.size and hashlib.sha256(content).hexdigest() == spec.sha256, 502, _INVALID)
    binary = content
    if spec.extracted_sha256:
        # Don't extract paths, links or metadata into the filesystem.
        with tarfile.open(fileobj=io.BytesIO(content), mode="r:gz") as archive:
            members = archive.getmembers()
            require(len(members) == 1 and members[0].isfile() and members[0].name == "cloudflared"
                    and members[0].size == spec.extracted_size, 502, _INVALID)
            binary = archive.extractfile(members[0]).read()
        require(hashlib.sha256(binary).hexdigest() == spec.extracted_sha256, 502, _INVALID)
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        dest = Path(tmp) / path.name
        dest.write_bytes(binary)
        dest.chmod(0o700)
        os.replace(dest, path)


async def _download(client, spec, update):
    release = f"https://github.com/cloudflare/cloudflared/releases/download/{VERSION}/{spec.name}"
    received = bytearray()
    for attempt in range(3):
        if attempt:
            await asyncio.sleep(attempt)
        url = release
        try:
            for _ in range(4):
                dest = urlsplit(url)
                require(dest.scheme == "https" and dest.netloc in _DOWNLOAD_HOSTS, 502, _INVALID)
                headers = {"Accept-Encoding": "identity"}
                if received:
                    headers["Range"] = f"bytes={len(received)}-"
                async with client.stream("GET", url, headers=headers) as res:
                    if res.is_redirect:
                        url = urljoin(url, res.headers["location"])
                        continue
                    if res.status_code == 200:
                        received.clear()
                    elif res.status_code == 206 and received:
                        require(res.headers.get("content-range") ==
                                f"bytes {len(received)}-{spec.size - 1}/{spec.size}", 502, _INVALID)
                    else:
                        break
                    async for block in res.aiter_bytes(65536):
                        require(len(received) + len(block) <= spec.size, 502, _INVALID)
                        received.extend(block)
                        update("download", len(received) * 100 // spec.size)
                    if len(received) == spec.size:
                        return bytes(received)
                    break
        except httpx.TransportError:
            pass
    raise HTTPException(503, _UNAVAILABLE)


async def executable(update):
    system = platform.system()
    spec = asset_for(system, platform.machine())
    folder = paths(system)[1]
    path = folder / spec.cache_name
    try:
        private_directory(folder, create=True)
        if not await asyncio.to_thread(_verify, path, spec):
            update("download", 0)
            async with httpx.AsyncClient(trust_env=False, follow_redirects=False,
                                         timeout=httpx.Timeout(35, connect=12)) as client:
                content = await asyncio.wait_for(_download(client, spec, update), timeout=240)
            await asyncio.to_thread(_install, path, spec, content)
            require(await asyncio.to_thread(_verify, path, spec), 502, _INVALID)
    except (httpx.HTTPError, asyncio.TimeoutError):
        raise HTTPException(503, _UNAVAILABLE) from None
    except (OSError, Blocked, tarfile.TarError):
        raise HTTPException(503, "无法准备连接组件，请检查电脑存储空间和缓存目录权限") from None
    return path
