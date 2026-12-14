"""Restore an npm lockfile inside the desktop Linux runtime."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from urllib.parse import urlsplit
import uuid
from weakref import WeakValueDictionary

from .base import SandboxSpec, WorkspacePathMap
from .desktop_container import configured_runtimes, container_command, desktop_image_id
from .macos_native import MAX_BYTES, _SUPERVISOR
from .native_python import native_python_executable
from .network_proxy import authorized_https_proxy, download_https_file

_NODE_ID = re.compile(r"node-[0-9a-f]{64}")
_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


def npm_artifacts(lock: bytes) -> dict[str, str]:
    data = json.loads(lock)
    if not isinstance(data, dict) or data.get("lockfileVersion") not in (2, 3):
        raise ValueError("需要 npm v2 或 v3 格式的 package-lock.json")
    packages = data.get("packages")
    if not isinstance(packages, dict) or "" not in packages or len(packages) > 1001:
        raise ValueError("npm 锁文件缺少项目记录或依赖超过 1000 项")
    artifacts: dict[str, str] = {}
    for directory, package in packages.items():
        if not directory:
            continue
        if not directory.startswith("node_modules/") or ".." in Path(directory).parts or not isinstance(package, dict):
            raise ValueError("npm 环境准备不支持本地链接或工作区依赖")
        if package.get("inBundle"):
            continue
        url, integrity = package.get("resolved"), package.get("integrity")
        if not isinstance(url, str) or not isinstance(integrity, str):
            raise ValueError(f"npm 依赖缺少下载地址或完整性摘要：{directory}")
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https" or parsed.netloc != "registry.npmjs.org"
            or parsed.query or parsed.fragment or not parsed.path.endswith(".tgz")
        ):
            raise ValueError(f"npm 依赖不在已支持的公开包源：{directory}")
        if not re.fullmatch(r"sha512-[A-Za-z0-9+/]{86}==", integrity):
            raise ValueError(f"npm 依赖缺少 SHA-512 摘要：{directory}")
        if url in artifacts and artifacts[url] != integrity:
            raise ValueError("同一个 npm 下载地址对应不同的完整性摘要")
        artifacts[url] = integrity
    return artifacts


def _integrity(data: bytes) -> str:
    return "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode("ascii")


def _cache_root(workspace: Path) -> Path:
    return workspace / ".tcode" / "runtime" / "node-environments"


def _node_manifest(workspace: Path, environment: str) -> tuple[Path, dict]:
    if not _NODE_ID.fullmatch(environment):
        raise ValueError("未知 Node.js 环境")
    stored = _cache_root(workspace) / environment
    packages = stored / "node_modules"
    if not packages.is_dir() or packages.resolve() != packages:
        raise ValueError("Node.js 环境未准备完成或不属于当前工作区")
    try:
        manifest = (stored / "manifest.json").read_bytes()
        parsed = json.loads(manifest)
        if environment != "node-" + hashlib.sha256(manifest).hexdigest():
            raise ValueError
    except (OSError, ValueError) as exc:
        raise ValueError("Node.js 环境清单损坏，请重新准备") from exc
    return packages, parsed


def node_runtime(workspace: Path, environment: str) -> str:
    _, manifest = _node_manifest(workspace, environment)
    return manifest.get("runtime", "default")


def node_packages(workspace: Path, environment: str, image: str) -> tuple[Path, str]:
    packages, parsed = _node_manifest(workspace, environment)
    if image != parsed["image"]:
        raise ValueError("Node.js 环境与当前容器镜像不匹配，请重新准备")
    subdirectory = parsed["project"]
    if Path(subdirectory).is_absolute() or ".." in Path(subdirectory).parts:
        raise ValueError("Node.js 环境目录无效")
    destination = (Path("/workspace") / subdirectory / "node_modules").as_posix()
    return packages, destination


def validate_node_project(mount: tuple[Path, str], workspace: Path, hashes: dict[str, str]) -> None:
    source, destination = mount
    project = Path(destination).parent.relative_to("/workspace")
    manifest = json.loads((source.parent / "manifest.json").read_bytes())
    for key, filename in (("package", "package.json"), ("lock", "package-lock.json")):
        if hashes.get((project / filename).as_posix()) != manifest[key]:
            raise ValueError("Node.js 项目依赖文件已变化，请重新准备环境")
    (workspace / project / "node_modules").mkdir(exist_ok=True)


async def _download(stage: Path, missing: dict[str, str], remaining: int, assert_active) -> None:
    async with authorized_https_proxy({"registry.npmjs.org"}, max_bytes=2 * MAX_BYTES) as proxy:
        for url, integrity in missing.items():
            assert_active()
            target = stage / "tarballs" / (hashlib.sha256(integrity.encode()).hexdigest() + ".tgz")
            downloaded = await download_https_file(proxy, stage, target, url, limit=remaining, assert_active=assert_active)
            if _integrity(downloaded) != integrity:
                raise ValueError("npm 下载文件与锁文件摘要不符")
            remaining -= len(downloaded)


async def _restore(stage: Path, workspace: Path, runtime: str, image: str, assert_active) -> None:
    command = (
        'for archive in /workspace/tarballs/*.tgz; do '
        '[ -f "$archive" ] || continue; npm cache add --offline --ignore-scripts "$archive" || exit; '
        'done; npm ci --offline --ignore-scripts --no-audit --no-fund --engine-strict'
    )
    spec = SandboxSpec("exec", command, WorkspacePathMap(workspace.name, workspace),
                       workspace, "/workspace", 120, "none")
    argv, cleanup = container_command(spec, stage, "tcode-env-" + uuid.uuid4().hex, runtime=runtime, image_id=image)
    process = await asyncio.create_subprocess_exec(
        native_python_executable(), "-I", "-S", "-B", "-c", _SUPERVISOR,
        env={"PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8"},
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    request = dict(argv=argv, cleanup=cleanup, cwd=str(stage), root=str(stage),
                   env={"PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8"}, timeout=120)
    process.stdin.write((json.dumps(request) + "\n").encode())
    stderr = asyncio.create_task(process.stderr.read())
    try:
        await process.stdin.drain()
        while not stderr.done():
            assert_active()
            await asyncio.wait({stderr}, timeout=0.25)
        errors = stderr.result()
        await process.wait()
    finally:
        process.stdin.close()
        await asyncio.gather(stderr, process.wait(), return_exceptions=True)
    if process.returncode:
        raise ValueError(errors.decode(errors="replace").strip()[-1500:] or "npm 环境准备失败")


def _select_node_runtime(package: dict, requested: str) -> str:
    if requested:
        return requested
    engines = package.get("engines")
    version = engines.get("node") if isinstance(engines, dict) else None
    if isinstance(version, str) and re.fullmatch(r"v?\d+(?:\.\d+){0,2}", version):
        runtimes = configured_runtimes()
        parts = version.removeprefix("v").split(".")
        for size in range(len(parts), 0, -1):
            name = "node-" + ".".join(parts[:size])
            if name in runtimes:
                return name
    return "default"


async def prepare_node_environment(
    workspace: Path,
    package: bytes,
    lockfile: bytes,
    project: str,
    *,
    runtime: str = "",
    archives: list[bytes],
    approve_network,
    assert_active,
) -> tuple[str, bool]:
    if Path(project).is_absolute() or ".." in Path(project).parts or "," in project:
        raise ValueError("Node.js 项目目录无效")
    required = npm_artifacts(lockfile)
    parsed_package = json.loads(package)
    if not isinstance(parsed_package, dict):
        raise ValueError("无效的 package.json")
    runtime = _select_node_runtime(parsed_package, runtime)
    image = await desktop_image_id(runtime)
    manifest = json.dumps({
        "image": image,
        "runtime": runtime,
        "package": hashlib.sha256(package).hexdigest(),
        "lock": hashlib.sha256(lockfile).hexdigest(),
        "project": project,
    }, sort_keys=True)
    environment = "node-" + hashlib.sha256(manifest.encode()).hexdigest()
    root = _cache_root(workspace)
    if root.resolve() != root:
        raise ValueError("环境缓存目录无效")
    lock = _locks.setdefault(str(root / environment), asyncio.Lock())
    async with lock:
        assert_active()
        try:
            node_packages(workspace, environment, image)
        except ValueError:
            pass
        else:
            return environment, True
        supplied = {_integrity(blob): blob for blob in archives}
        if set(supplied) - set(required.values()):
            raise ValueError("提供的 npm 压缩包与锁文件不匹配")
        remaining = MAX_BYTES - sum(map(len, supplied.values()))
        if remaining < 0:
            raise ValueError("npm 压缩包超过 64 MiB")
        missing_by_integrity = {value: url for url, value in required.items() if value not in supplied}
        missing = {url: value for value, url in missing_by_integrity.items()}
        if missing and not await approve_network(sorted(missing), ["registry.npmjs.org"]):
            raise ValueError("依赖下载未获授权")
        assert_active()
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        stage = Path(tempfile.mkdtemp(prefix=".prepare-", dir=root))
        try:
            (stage / "package.json").write_bytes(package)
            (stage / "package-lock.json").write_bytes(lockfile)
            tarballs = stage / "tarballs"
            tarballs.mkdir()
            for integrity, content in supplied.items():
                name = hashlib.sha256(integrity.encode()).hexdigest() + ".tgz"
                (tarballs / name).write_bytes(content)
            if missing:
                async with asyncio.timeout(120):
                    await _download(stage, missing, remaining, assert_active)
            await _restore(stage, workspace, runtime, image, assert_active)
            shutil.rmtree(tarballs)
            (stage / "node_modules").mkdir(exist_ok=True)
            (stage / "manifest.json").write_text(manifest, encoding="utf-8")
            assert_active()
            stage.rename(root / environment)
        finally:
            shutil.rmtree(stage, ignore_errors=True)
        return environment, False
