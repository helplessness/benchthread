"""Prepare workspace-owned Python dependencies separately from task execution."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import ensurepip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import sysconfig
import tempfile
from weakref import WeakValueDictionary

from packaging.requirements import Requirement

from .macos_native import MAX_BYTES, _SUPERVISOR, profile
from .network_proxy import authorized_https_proxy

_PACKAGE_HOSTS = {"pypi.org", "files.pythonhosted.org"}
_ENVIRONMENT_ID = re.compile(r"python-[0-9a-f]{64}")
_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


def normalize_requirements(values: list[str]) -> tuple[str, ...]:
    if len(values) > 200:
        raise ValueError("每次最多准备 200 项 Python 依赖")
    requirements = set()
    for value in values:
        requirement = Requirement(value)
        if requirement.url is not None:
            raise ValueError("Python 依赖须使用包名和版本约束。直接 URL 请先通过文件导入取得 wheel")
        requirements.add(str(requirement))
    if not requirements:
        raise ValueError("请提供 Python 依赖")
    return tuple(sorted(requirements))


def _cache_root(workspace: Path) -> Path:
    return workspace / ".tcode" / "runtime" / "python-environments"


def _python_runtime() -> dict[str, str]:
    return {
        "version": sys.version,
        "abi": sysconfig.get_platform(),
        "executable": str(Path(sys.executable).resolve()),
    }


def environment_packages(workspace: Path, environment: str) -> Path:
    if not _ENVIRONMENT_ID.fullmatch(environment):
        raise ValueError("未知 Python 环境")
    root = _cache_root(workspace)
    directory = root / environment
    packages = directory / "packages"
    if (not packages.is_dir() or not (directory / "manifest.json").is_file()
            or root.resolve() != root or packages.resolve() != packages):
        raise ValueError("Python 环境未准备完成或不属于当前工作区")
    try:
        manifest = (directory / "manifest.json").read_bytes()
        current = json.loads(manifest).get("runtime") == _python_runtime()
    except (OSError, ValueError, AttributeError):
        current = False
    if not current or environment != "python-" + hashlib.sha256(manifest).hexdigest():
        raise ValueError("Python 环境与当前运行时不匹配，请重新准备")
    return packages


@asynccontextmanager
async def _network(online: bool):
    if not online:
        yield None
        return
    async with authorized_https_proxy(_PACKAGE_HOSTS, max_bytes=2 * MAX_BYTES) as proxy:
        yield proxy


async def _install(directory: Path, requirements: tuple[str, ...], *, online: bool) -> None:
    wheel = next(Path(ensurepip.__file__).parent.glob("_bundled/pip-*.whl"), None)
    if wheel is None:
        raise ValueError("当前 Python 没有可用的内置 pip")
    args = [
        sys.executable, "-I", "-c",
        'import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); runpy.run_module("pip", run_name="__main__")',
        str(wheel), "--isolated", "--disable-pip-version-check", "--no-cache-dir", "install",
        "--only-binary", ":all:", "--target", str(directory / "packages"),
        "--report", str(directory / "install-report.json"),
    ]
    env = {
        "PATH": f"{Path(sys.prefix) / 'bin'}:/usr/bin:/bin",
        "HOME": str(directory),
        "TMPDIR": str(directory),
        "PIP_CONFIG_FILE": "/dev/null",
    }
    policy = profile(directory, extra_read=(wheel,))
    async with _network(online) as proxy:
        if proxy:
            env.update(HTTPS_PROXY=proxy.url, HTTP_PROXY=proxy.url)
            policy = policy.replace("(deny network*)", f'(allow network-outbound (remote ip "localhost:{proxy.port}"))')
            args.extend(["--index-url", "https://pypi.org/simple"])
        else:
            args.extend(["--no-index", "--find-links", str(directory / "wheels")])
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-S", "-c", _SUPERVISOR,
            env={"PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8"},
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        request = dict(argv=["/usr/bin/sandbox-exec", "-p", policy, *args, *requirements],
                       cwd=str(directory), root=str(directory), env=env, timeout=120)
        process.stdin.write((json.dumps(request) + "\n").encode())
        try:
            await process.stdin.drain()
            errors = await process.stderr.read()
            await process.wait()
        finally:
            process.stdin.close()
            if process.returncode is None:
                await process.wait()
        if process.returncode:
            detail = errors.decode(errors="replace")[-1200:]
            if proxy:
                detail = detail.replace(proxy.url, "[approved package proxy]")
            raise ValueError(detail.strip() or f"Python 依赖准备失败（{process.returncode}）")


async def prepare_python_environment(
    workspace: Path,
    requirements: tuple[str, ...],
    *,
    wheels: dict[str, bytes],
    approve_network,
    assert_active,
) -> tuple[str, bool]:
    if sum(map(len, wheels.values())) > MAX_BYTES or any(
        not re.fullmatch(r"[A-Za-z0-9_.+-]+\.whl", name) for name in wheels
    ):
        raise ValueError("wheel 文件名无效或总大小超过 64 MiB")
    manifest = json.dumps({
        "runtime": _python_runtime(),
        "requirements": requirements,
        "wheels": {name: hashlib.sha256(data).hexdigest() for name, data in wheels.items()},
    }, ensure_ascii=False, sort_keys=True)
    environment = "python-" + hashlib.sha256(manifest.encode()).hexdigest()
    root = _cache_root(workspace)
    if root.resolve() != root:
        raise ValueError("环境缓存目录无效")
    lock = _locks.setdefault(str(root / environment), asyncio.Lock())
    async with lock:
        assert_active()
        try:
            environment_packages(workspace, environment)
        except ValueError:
            pass
        else:
            return environment, True

        if not wheels and not await approve_network(requirements, sorted(_PACKAGE_HOSTS)):
            raise ValueError("依赖下载未获授权")
        assert_active()
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        stage = Path(tempfile.mkdtemp(prefix=".prepare-", dir=root))
        try:
            if wheels:
                wheelhouse = stage / "wheels"
                wheelhouse.mkdir()
                for filename, data in wheels.items():
                    (wheelhouse / filename).write_bytes(data)
            await _install(stage, requirements, online=not wheels)
            if wheels:
                shutil.rmtree(wheelhouse)
            (stage / "manifest.json").write_text(manifest, encoding="utf-8")
            assert_active()
            stage.rename(root / environment)
        finally:
            shutil.rmtree(stage, ignore_errors=True)
        return environment, False
