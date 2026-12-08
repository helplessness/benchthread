"""Resolve and authenticate Debian packages with offline APT and approved HTTPS downloads."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
import re
import shlex
import tempfile
from urllib.parse import quote, unquote, urlsplit
import uuid

from .container_environment import _docker
from .desktop_container import desktop_image_id, docker_configuration
from .network_proxy import authorized_https_proxy, download_https_file

_MIRROR = "deb.debian.org"
_ARCHIVE_URL = f"https://{_MIRROR}/debian/"
_PACKAGE = re.compile(r"[a-z0-9][a-z0-9+.-]{0,127}(?:=[0-9][a-zA-Z0-9.+:~_-]{0,127})?")
_LIMIT = 64 * 1024 * 1024

_APT_CONFIG = '''
Dir::Etc::Parts "-";
Dir::Etc::main "-";
Dir::Etc::sourcelist "/mirror/sources.list";
Dir::Etc::sourceparts "-";
Dir::State::lists "/tmp/lists";
Dir::Cache "/tmp/cache";
Acquire::By-Hash "false";
Acquire::Languages "none";
Acquire::ForceHash "SHA256";
APT::Update::Error-Mode "any";
APT::Sandbox::User "root";
'''

_RESOLVE = '''
mkdir -p /tmp/lists/partial /tmp/cache/archives/partial
export APT_CONFIG=/mirror/apt.conf
/usr/bin/apt-get update
/usr/bin/apt-get --print-uris --download-only --no-install-recommends --no-remove -y install "$@"
'''


def package_downloads(plan: str) -> list[tuple[str, int, str]]:
    result: list[tuple[str, int, str]] = []
    for line in plan.splitlines():
        if not line.startswith("'"):
            continue
        uri, _filename, size, digest = shlex.split(line)
        parsed = urlsplit(uri)
        path = unquote(parsed.path, errors="strict")
        if (
            parsed.scheme != "file" or parsed.netloc or parsed.query or parsed.fragment
            or not re.fullmatch(r"/mirror/pool/main/(?:[A-Za-z0-9_+.~-]+/)*[A-Za-z0-9_+.~-]+\.deb", path)
            or ".." in Path(path).parts or "." in Path(path).parts
            or not size.isascii() or not size.isdigit() or not re.fullmatch(r"SHA256:[a-f0-9]{64}", digest)
        ):
            raise ValueError("APT 返回的软件包来源或 SHA-256 摘要无效")
        result.append((_ARCHIVE_URL + quote(path.removeprefix("/mirror/"), safe="/"), int(size), digest[7:]))
    if len(result) > 100 or sum(size for _, size, _ in result) > _LIMIT:
        raise ValueError("系统包超过 100 项或 64 MiB")
    return result


async def debian_packages(
    runtime: str, packages: list[str], *, approve_network, assert_active,
) -> tuple[str, list[bytes]]:
    if not packages or any(not _PACKAGE.fullmatch(item) for item in packages):
        raise ValueError("请提供 Debian 包名或包名=版本")
    cli, _ = docker_configuration(runtime)
    image = await desktop_image_id(runtime)
    identifier = "tcode-apt-" + uuid.uuid4().hex
    run = [
        "run", "--name", identifier, "--rm", "--pull", "never", "--network", "none",
        "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--user", "0:0", "--pids-limit", "64", "--memory", "768m", "--cpus", "1",
        "--log-driver", "none", "--tmpfs", "/tmp:rw,nosuid,nodev,size=192m",
        "--label", "tcode.desktop.preparing=true",
    ]
    try:
        distro = await _docker(
            cli, *run, "--entrypoint", "/bin/sh", image, "-ec",
            '. /etc/os-release; printf "%s %s " "$ID" "$VERSION_CODENAME"; /usr/bin/dpkg --print-architecture',
            assert_active=assert_active,
        )
        fields = distro.split()
        if (
            len(fields) != 3 or fields[0] != "debian" or fields[1] not in {"bookworm", "trixie"}
            or fields[2] not in {"amd64", "arm64"}
        ):
            raise ValueError("在线系统依赖支持 Debian bookworm/trixie 的 amd64 和 arm64 工具链")
        _, suite, architecture = fields
        if not await approve_network(packages, [_MIRROR]):
            raise ValueError("系统依赖下载未获授权")
        assert_active()
        with tempfile.TemporaryDirectory(prefix="tcode-apt-inputs-") as temp:
            stage = Path(temp).resolve()
            (stage / "apt.conf").write_text(_APT_CONFIG)
            (stage / "sources.list").write_text(
                f"deb [arch={architecture} signed-by=/usr/share/keyrings/debian-archive-keyring.gpg] file:/mirror {suite} main\n",
            )
            metas = [f"dists/{suite}/InRelease", f"dists/{suite}/main/binary-{architecture}/Packages.xz"]
            metadata_bytes = 0
            async with asyncio.timeout(120), authorized_https_proxy({_MIRROR}, max_bytes=2 * _LIMIT) as proxy:
                for relative in metas:
                    target = stage / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    metadata_bytes += len(await download_https_file(
                        proxy, stage, target, _ARCHIVE_URL + relative,
                        limit=_LIMIT - metadata_bytes, assert_active=assert_active,
                    ))
                plan = await _docker(
                    cli, *run, "--mount", f"type=bind,src={stage},dst=/mirror,readonly",
                    "--entrypoint", "/bin/sh", image, "-ec", _RESOLVE, "tcode-apt", *packages,
                    timeout=40, assert_active=assert_active, require_complete_output=True,
                )
                debs: list[bytes] = []
                for index, (url, size, digest) in enumerate(package_downloads(plan)):
                    content = await download_https_file(
                        proxy, stage, stage / f"{index:03}.deb", url, limit=size, assert_active=assert_active,
                    )
                    if len(content) != size or hashlib.sha256(content).hexdigest() != digest:
                        raise ValueError("系统包内容与签名索引中的 SHA-256 摘要不符")
                    debs.append(content)
                return image, debs
    finally:
        try:
            await _docker(cli, "rm", "-f", identifier)
        except (OSError, ValueError, TimeoutError):
            pass
