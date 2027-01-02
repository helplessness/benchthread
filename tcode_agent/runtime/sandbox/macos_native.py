"""Offline Seatbelt jobs over private workspace copies or a project worktree."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import AsyncExitStack, contextmanager
import hashlib
import http.client
import json
import os
from pathlib import Path
import shlex
import signal
import shutil
import stat
import subprocess
import socket
import sys
import tempfile
import uuid
from typing import BinaryIO, NamedTuple

from ...atomic_storage import apply_reviewed_file
from .base import SandboxJob, SandboxJobStatus, SandboxResult, SandboxSpec
from .native_python import native_python_executable, native_python_prefix
from .native_temp import host_tmp_root

MAX_BYTES = 64 * 1024 * 1024
MAX_FILES = 2000
MAX_OUTPUT = 512 * 1024
MAX_SNAPSHOT_DEPTH = 32
FILE_COPY_CHUNK = 1024 * 1024

# The shared command policy can normalize an explicit workspace path to this
# alias. Resolve it for shell navigation without rewriting code or heredocs.
_NATIVE_SHELL = '''cd() {
    case "${1-}" in
        /workspace|/workspace/*)
            local directory="$1"
            shift
            builtin cd -- "$TALL_WORKSPACE${directory#/workspace}" "$@"
            ;;
        *) builtin cd "$@" ;;
    esac
}
'''


@contextmanager
def _open_result(root, relative):
    from .workspace_snapshot import _parent_fd

    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        with _parent_fd(descriptor, relative) as (parent, name):
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(fd, 'rb') as stream:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError('结果不是普通文件')
                yield stream
    finally:
        os.close(descriptor)


def _publish_changes(exported, before, after, publish, metadata, prefix, source_hashes=None):
    changes = [rel for rel in after if before.get(rel) != after[rel] and ".devcontainer" not in Path(rel).parts]
    files = metadata['artifacts'] = []
    outputs = metadata.setdefault('published_outputs', []) if prefix else None
    original = before if source_hashes is None else source_hashes
    for index, rel in enumerate(changes):
        try:
            with _open_result(exported, rel) as stream:
                published = publish(prefix + rel, stream, None if prefix else original.get(rel), source_sha256=after[rel])
            if published is None:
                raise ValueError('结果未写回')
        except Exception as exc:
            remaining = [prefix + path for path in changes[index:]]
            metadata['unpublished_artifacts'] = remaining
            raise ValueError(f'{exc}；已写回 {len(files)} 项：{files[:10]}；'
                             f'未写回 {len(remaining)} 项：{remaining[:10]}（名称最多显示 10 项）') from exc
        files.append(prefix + rel)
        if outputs is not None and len(outputs) < 256:
            outputs.append({"path": prefix + rel, "sha256": after[rel], "size": published.size})

_jobs: dict[str, dict] = {}
_starting = 0

# Supervisor is trusted and has no task imports. Task stdin never receives the
# control channel or credentials. Limits apply only to the sandboxed child.
_SUPERVISOR = r'''
import json, os, resource, selectors, signal, subprocess, sys, time
cfg=json.loads(sys.stdin.readline())
def limits():
    resource.setrlimit(resource.RLIMIT_CORE, (0,0))
    resource.setrlimit(resource.RLIMIT_CPU, (cfg['timeout'],cfg['timeout']))
    resource.setrlimit(resource.RLIMIT_FSIZE, (67108864,67108864))
    resource.setrlimit(resource.RLIMIT_NOFILE, (128,128))
child=None
def stop(*args):
    if child is not None:
        if cfg.get('process_group'):
            try: os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError: pass
        elif child.poll() is None: child.kill()
    if args: sys.exit(125)
signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGINT, stop)
poll=selectors.DefaultSelector(); poll.register(sys.stdin,selectors.EVENT_READ)
deadline=time.monotonic()+cfg['timeout']
def check_control(wait):
    if poll.select(wait) and not os.read(sys.stdin.fileno(),1024): sys.exit(125)
    if time.monotonic() >= deadline: sys.exit(124)
def docker(argv):
    global child
    child=subprocess.Popen(argv, cwd=cfg['cwd'], env=cfg['env'], stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, close_fds=True)
    while True:
        try: output,_=child.communicate(timeout=.2); break
        except subprocess.TimeoutExpired: check_control(0)
    if child.returncode: raise RuntimeError('Compose 启动操作失败')
    return output
next_check=0
try:
    for step in cfg.get('startup',()):
        check_control(0)
        docker(step['argv'])
        if not step.get('check'): continue
        while True:
            status=json.loads(docker(step['check']))
            condition=step['condition']
            if ((condition=='service_started' and status['Running'])
                or (condition=='service_healthy' and status.get('Health',{}).get('Status')=='healthy')
                or (condition=='service_completed_successfully' and status['Status']=='exited' and status['ExitCode']==0)):
                break
            if status['Status'] in ('exited','dead') or status.get('Health',{}).get('Status')=='unhealthy':
                raise RuntimeError('Compose 服务 '+step['service']+' 未就绪')
            check_control(.2)
    check_control(0)
    child=subprocess.Popen(cfg['argv'], cwd=cfg['cwd'], env=cfg['env'], stdin=subprocess.DEVNULL,
                           close_fds=True, start_new_session=True, preexec_fn=limits)
    while child.poll() is None:
        check_control(.1)
        if time.monotonic() >= next_check:
            next_check=time.monotonic()+.2
            total=0; count=0
            for parent,dirs,files in os.walk(cfg['root'],followlinks=False):
                count+=len(dirs)+len(files)
                for name in files:
                    try: total+=os.lstat(os.path.join(parent,name)).st_size
                    except FileNotFoundError: pass
                if count>4000 or total>134217728:
                    stop(); child.wait(); sys.exit(126)
    sys.exit(child.returncode if child.returncode >= 0 else 128-child.returncode)
except (OSError, ValueError, RuntimeError) as error:
    print(str(error), file=sys.stderr)
    sys.exit(127)
finally:
    stop()
    if child is not None: child.wait()
    for command in cfg.get('cleanup',()):
        try:
            subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=10, close_fds=True)
        except (OSError, subprocess.TimeoutExpired):
            pass
'''


def _literal(path: Path | str) -> str:
    return json.dumps(str(path), ensure_ascii=True)


def profile(
    root: Path,
    *,
    read_only: Path | None = None,
    extra_read: tuple[Path, ...] = (),
    extra_write: tuple[Path, ...] = (),
    project_worktree: Path | None = None,
    allow_fork: bool = False,
) -> str:
    # No /Users, whole project, Homebrew prefix, blanket read or Mach service grant.
    python_prefix = native_python_prefix()
    python_roots = (python_prefix.resolve(),) if getattr(sys, 'frozen', False) else (
        Path(sys.base_prefix).resolve(), (python_prefix / 'bin').resolve(), (python_prefix / 'lib').resolve(),
    )
    roots = {Path('/bin'), Path('/usr/bin'), Path('/usr/lib'), Path('/System/Library'),
             Path('/System/Volumes/Preboot/Cryptexes/OS'), *python_roots,
             root.resolve(), *[path.resolve() for path in extra_read],
             *[path.resolve() for path in extra_write]}
    reads = ' '.join(f'(subpath {_literal(path)})' for path in sorted(roots))
    # Public system MIME data used by standard-library mimetypes and document libraries.
    mime_types = Path('/etc/apache2/mime.types')
    if mime_types.is_file():
        reads += f' (literal {_literal(mime_types.resolve())})'
    venv_config = (python_prefix / 'pyvenv.cfg').resolve()
    if venv_config.is_file():
        reads += f' (literal {_literal(venv_config)})'
    return '\n'.join([
        '(version 1)', '(deny default)', '(allow process-exec)',
        '(allow sysctl-read)', '(allow file-read-metadata)',
        f'(allow file-read* (literal "/") (literal "/dev/null") (literal "/dev/urandom") (literal {_literal(native_python_executable().resolve())}) {reads})',
        f'(allow file-write* (literal "/dev/null") (subpath {_literal(root.resolve())}) '
        + ' '.join(f'(subpath {_literal(path.resolve())})' for path in extra_write) + ')',
        *([f'(deny file-write* (subpath {_literal(read_only.resolve())}))'] if read_only else []),
        '(deny network*)',
        '(allow process-fork)' if allow_fork or project_worktree else '(deny process-fork)',
        *(f"(deny file-write* (subpath {_literal(project_worktree / name)}))"
          for name in (".git", ".tcode") if project_worktree),
    ])


def _project_command(root: Path, project: Path, command: list[str], proxy=None, service_ports=(), extra_write=()):
    prefixes = tuple(path for path in (
        Path("/opt/homebrew"), Path("/usr/local"), Path("/Library/Developer/CommandLineTools"),
    ) if path.is_dir())
    tls = (Path("/private/etc/ssl/cert.pem").resolve(), Path("/private/etc/ssl/openssl.cnf").resolve()) if proxy else ()
    toolchain = profile(root, extra_read=(*prefixes, *tls, Path("/Library/Frameworks/Python.framework")),
                        extra_write=(project, *extra_write), project_worktree=project)
    path = ":".join(map(str, (project / ".venv/bin", project / "node_modules/.bin",
                            *(entry / "bin" for entry in prefixes), native_python_prefix() / "bin")))
    env = {
        "PATH": path + ":/usr/bin:/bin", "HOME": str(root / "home"), "TMPDIR": str(root / "tmp"),
        "LANG": "en_US.UTF-8", "TALL_WORKSPACE": str(project),
        "PIP_DISABLE_PIP_VERSION_CHECK": "1", "PIP_NO_INDEX": "1", "npm_config_offline": "true",
    }
    if proxy:
        toolchain = toolchain.replace("(deny network*)", f'(allow network-outbound (remote ip "localhost:{proxy.port}"))')
        toolchain += '\n(allow mach-lookup (global-name "com.apple.trustd.agent") (global-name "com.apple.trustd"))'
        env.update(HTTPS_PROXY=proxy.url, https_proxy=proxy.url, PIP_NO_INDEX="0", npm_config_offline="false")
    elif service_ports:
        rules = "\n".join(
            f'(allow network-bind network-inbound (local ip "localhost:{port}"))' for port in service_ports
        )
        toolchain = toolchain.replace("(deny network*)", rules)
    return ["/usr/bin/sandbox-exec", "-p", toolchain, *command], env


async def run_project_setup(project: Path, command: list[str], *, hosts=(), approve=None, assert_active=None) -> None:
    async with AsyncExitStack() as stack:
        proxy = None
        if hosts:
            from .network_proxy import authorized_https_proxy
            if approve is None or not await approve(["本地项目 setup 依赖"], hosts):
                raise ValueError("项目依赖下载未获授权")
            proxy = await stack.enter_async_context(authorized_https_proxy(set(hosts), max_bytes=128 * 1024 * 1024))
        if assert_active:
            assert_active()
        directory = stack.enter_context(tempfile.TemporaryDirectory(prefix="tcode-project-setup-"))
        root = Path(directory).resolve()
        (root / "home").mkdir()
        (root / "tmp").mkdir()
        argv, env = _project_command(root, project, command, proxy)
        proc = await asyncio.create_subprocess_exec(
            native_python_executable(), "-I", "-S", "-B", "-c", _SUPERVISOR, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            env={"PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8"}, start_new_session=True,
        )
        settings = {"argv": argv, "cwd": str(project), "env": env, "root": str(root),
                    "timeout": 120, "process_group": True}
        log = bytearray()
        async def collect():
            while chunk := await proc.stdout.read(16384):
                log.extend(chunk)
                del log[:-4096]
            await proc.wait()

        output = asyncio.create_task(collect())
        try:
            proc.stdin.write((json.dumps(settings) + "\n").encode())
            await proc.stdin.drain()
            while not output.done():
                if assert_active:
                    assert_active()
                await asyncio.wait({output}, timeout=.2)
            await output
        finally:
            proc.stdin.close()
            await asyncio.gather(output, return_exceptions=True)
        if proc.returncode:
            details = log.decode(errors="replace").strip()
            if proxy:
                details = details.replace(proxy.url, "本机依赖代理")
            raise ValueError(f"本地项目 setup 失败（退出码 {proc.returncode}）" + (f"\n{details}" if details else ""))


def _request_native_service(supervisor_pid: int, port: int, path: str) -> tuple[int, str, bytes]:
    from .desktop_container import validate_service_request

    validate_service_request(port, path)
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        connection.connect()
        client_port = connection.sock.getsockname()[1]
        endpoint = f"n127.0.0.1:{port}->127.0.0.1:{client_port}"
        result = subprocess.run(
            ["/usr/sbin/lsof", "-nP", "-a", f"-iTCP@127.0.0.1:{port}", "-sTCP:ESTABLISHED", "-Fpn"],
            capture_output=True, text=True, timeout=3,
        )
        candidates = [section.partition("\n")[0] for section in result.stdout.split("\np")
                      if endpoint in section.splitlines()]
        if len(candidates) != 1:
            raise ValueError("无法确认该端口由当前原生任务提供")
        group = os.getpgid(int(candidates[0].removeprefix("p")))
        parent = subprocess.run(
            ["/bin/ps", "-o", "ppid=", "-p", str(group)], capture_output=True, text=True, timeout=2,
        ).stdout.strip()
        if parent != str(supervisor_pid):
            raise ValueError("该端口不属于当前原生任务")
        connection.request("GET", path)
        response = connection.getresponse()
        limit = 512 * 1024
        body = response.read(limit + 1)
        if len(body) > limit:
            raise ValueError("服务响应超过 512 KiB")
        return response.status, response.getheader("Content-Type", "").split(";", 1)[0].strip().lower(), body
    except (http.client.HTTPException, subprocess.SubprocessError) as exc:
        raise ValueError("无法读取当前原生服务") from exc
    finally:
        connection.close()


def probe() -> bool:
    """Exercise real positive and negative operations, not profile text alone."""
    if sys.platform != 'darwin':
        return False
    try:
        with tempfile.TemporaryDirectory(prefix='tcode-seatbelt-') as directory, socket.socket() as server:
            parent = Path(directory).resolve()
            work = parent / 'work'; work.mkdir()
            secret = parent / 'fake-secret'; secret.write_text('probe-only')
            server.bind(('127.0.0.1', 0)); server.listen()
            with socket.create_connection(server.getsockname(), timeout=1): pass
            script = '''import errno,os,socket,sys
from pathlib import Path
Path('allowed').write_text('ok')
assert Path('allowed').read_text()=='ok'
for action in (lambda:Path(sys.argv[1]).read_text(),lambda:Path(sys.argv[1]).write_text('bad'),lambda:socket.create_connection(('127.0.0.1',int(sys.argv[2])),timeout=1),os.fork):
 try: action()
 except OSError as exc: assert exc.errno in (errno.EPERM,errno.EACCES),str(exc)
 else: raise AssertionError('sandbox boundary failed')
print('seatbelt-ok')'''
            result = subprocess.run(['/usr/bin/sandbox-exec', '-p', profile(work), native_python_executable(), '-I', '-S', '-B', '-c', script, str(secret), str(server.getsockname()[1])],
                cwd=work, env={'PATH':'/usr/bin:/bin', 'HOME':str(work)}, capture_output=True, text=True, timeout=5, close_fds=True)
            return result.returncode == 0 and result.stdout.strip() == 'seatbelt-ok' and secret.read_text() == 'probe-only'
    except (OSError, subprocess.SubprocessError):
        return False


def _excluded(name: str) -> bool:
    return name.startswith('.') or name in {'node_modules', '__pycache__', 'config', 'mcp.json', 'plugins.json', 'tcode.json'}


def _registered_agent_workspace(expected: Path, workspace: Path, session_id: str) -> bool:
    try:
        relative = workspace.relative_to(expected)
        if len(relative.parts) == 3 and relative.parts[:2] == ('.tcode', 'agent-snapshots'):
            strategy = 'snapshot'
        elif len(relative.parts) == 4 and relative.parts[:3] == ('.tcode', 'runs', 'protein'):
            strategy = 'protein_run'
        else:
            return False
        metadata_path = expected / '.tcode' / 'agent-workspaces' / f'{relative.parts[-1]}.json'
        if metadata_path.is_symlink():
            return False
        metadata = json.loads(metadata_path.read_text(encoding='utf-8'))
        return (
            metadata.get('strategy') == strategy
            and metadata.get('isolated') is True
            and bool(session_id)
            and str(metadata.get('session_id') or '') == str(session_id or '')
            and Path(str(metadata.get('control_workdir') or '')).resolve(strict=True) == expected
            and Path(str(metadata.get('execution_workdir') or '')).resolve(strict=True) == workspace
        )
    except (OSError, ValueError, json.JSONDecodeError):
        return False


def _selected_snapshot_entries(fd: int, names: list[str]):
    if sys.platform == "darwin":
        import fcntl

        # Match the directory entry's actual spelling, including on case-insensitive volumes.
        # O_SYMLINK opens the link itself so the ordinary snapshot rules can reject or record it.
        flags = os.O_EVTONLY | os.O_SYMLINK | os.O_NONBLOCK
        for index, name in enumerate(names):
            try:
                entry = os.open(name, flags, dir_fd=fd)
                try:
                    path = fcntl.fcntl(entry, fcntl.F_GETPATH, bytes(1024)).split(b"\0", 1)[0]
                    info = os.fstat(entry) if os.path.basename(path) == os.fsencode(name) else None
                finally:
                    os.close(entry)
            except FileNotFoundError:
                continue
            except OSError:
                # If descriptor metadata is unavailable, enumerate this directory once.
                names = names[index:]
                break
            if info is not None:
                yield name, info
        else:
            return
    existing = set(os.listdir(fd))
    for name in names:
        if name in existing:
            yield name, os.stat(name, dir_fd=fd, follow_symlinks=False)


def copy_tree(
    source: Path | int, destination: Path, *, relative_paths: set[str] | None = None,
    preserve_executable: bool = False,
    setup_links: dict[str, str] | None = None,
    ignored_setup_links: frozenset[str] = frozenset(),
    managed_workspace: bool = False,
) -> dict[str, str]:
    """Copy using directory descriptors; reject links/devices and bound inputs."""
    # The live task store and its journals are not inputs. Never reserve
    # names in user-selected project roots, skills or exported results.
    internal = set()
    if managed_workspace and isinstance(source, Path):
        from ..shared_tracker import SharedTracker

        tracker = SharedTracker.db_path(str(source))
        if tracker != source and tracker.is_relative_to(source):
            name = tracker.relative_to(source)
            internal = {name.with_name(name.name + suffix) for suffix in ("", "-wal", "-shm", "-journal")}
    hashes: dict[str, str] = {}
    total = 0
    entries = 0
    selected = None
    if relative_paths is not None:
        selected = {}
        for value in relative_paths:
            parent = Path()
            for name in value.split("/", MAX_SNAPSHOT_DEPTH + 1)[:MAX_SNAPSHOT_DEPTH + 1]:
                if name in {"", ".", ".."} or "\0" in name:
                    break
                selected.setdefault(parent, set()).add(name)
                parent /= name

    def visit(fd: int, target: Path, relative: Path):
        nonlocal total, entries
        if len(relative.parts) > MAX_SNAPSHOT_DEPTH:
            raise ValueError('本地执行输入目录超过 32 层')
        inside_devcontainer = ".devcontainer" in relative.parts

        def included(name):
            if internal and relative / name in internal:
                return False
            if inside_devcontainer:
                return name in {"devcontainer.json", "system-packages.txt", "Dockerfile"} or (
                    not name.startswith(".") and
                    (name.endswith((".deb", ".Dockerfile", ".yaml", ".yml")) or name.startswith("Dockerfile."))
                )
            return setup_links is not None or not _excluded(name) or name == ".devcontainer"

        names = sorted(
            name for name in (os.listdir(fd) if selected is None else selected.get(relative, ()))
            if included(name)
        )
        if not names:
            return
        snapshot_entries = (
            ((name, os.stat(name, dir_fd=fd, follow_symlinks=False)) for name in names)
            if selected is None else _selected_snapshot_entries(fd, names)
        )
        for name, info in snapshot_entries:
            rel = relative / name
            entries += 1
            if entries > 4000:
                raise ValueError('本地执行输入目录项过多')
            if stat.S_ISLNK(info.st_mode) and setup_links is not None:
                setup_links[rel.as_posix()] = os.readlink(name, dir_fd=fd)
            elif stat.S_ISLNK(info.st_mode) and rel.as_posix() in ignored_setup_links:
                continue
            elif stat.S_ISDIR(info.st_mode):
                if inside_devcontainer:
                    continue
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    if relative_paths is None:
                        (target / name).mkdir()
                    visit(child, target / name, rel)
                finally:
                    os.close(child)
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and name != ".devcontainer":
                if len(hashes) >= MAX_FILES or total + info.st_size > MAX_BYTES:
                    raise ValueError('本地执行输入超过 2000 个文件或 64 MiB，请使用较小工作区')
                child = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
                try:
                    actual = os.fstat(child)
                    if not stat.S_ISREG(actual.st_mode) or actual.st_nlink != 1:
                        raise ValueError('文件身份在读取前发生变化')
                    with os.fdopen(child, 'rb', closefd=False) as stream:
                        if relative_paths is None:
                            execute_bits = actual.st_mode & 0o111 if preserve_executable else 0
                            size, digest = _copy_snapshot_file(stream, target, name, MAX_BYTES - total, execute_bits)
                        else:
                            size, digest = _publish_snapshot_file(stream, destination, rel.as_posix(), MAX_BYTES - total)
                    total += size
                    hashes[rel.as_posix()] = digest
                finally:
                    os.close(child)
            else:
                raise ValueError(f'本地隔离不接收符号链接、硬链接或特殊文件：{rel}')
    fd = os.dup(source) if isinstance(source, int) else os.open(source, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        visit(fd, destination, Path())
    finally:
        os.close(fd)
    return hashes


class WorkspaceFileExists(ValueError):
    """A create-only publication found an existing workspace file."""


class PublishedFile(NamedTuple):
    size: int
    sha256: str | None


def _copy_and_hash(source, target, limit):
    digest = hashlib.sha256()
    size = 0
    chunk_size = FILE_COPY_CHUNK if limit is None else min(FILE_COPY_CHUNK, limit + 1)
    buffer = memoryview(bytearray(chunk_size))
    while count := source.readinto(buffer if limit is None else buffer[:limit - size + 1]):
        size += count
        if limit is not None and size > limit:
            raise ValueError('本地执行输入超过 64 MiB')
        chunk = buffer[:count]
        digest.update(chunk)
        if target is not None:
            target.write(chunk)
    return size, digest.hexdigest()


@contextmanager
def _publication_target(root, relative):
    path = Path(relative)
    parts = path.parts
    if not parts or path.is_absolute() or any(part in {'.', '..'} or _excluded(part) for part in parts):
        raise ValueError('不允许写入管理文件或工作区之外')
    fd = os.dup(root) if isinstance(root, int) else os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            try:
                os.mkdir(part, mode=0o700, dir_fd=fd)
            except FileExistsError:
                pass
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd, parts[-1]
    finally:
        os.close(fd)


@contextmanager
def _staged_file(fd, *, mode=0o600):
    name = '.native-' + uuid.uuid4().hex
    out = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode, dir_fd=fd)
    try:
        with os.fdopen(out, 'wb') as stream:
            yield name, stream
    finally:
        try:
            os.unlink(name, dir_fd=fd)
        except FileNotFoundError:
            pass


def _destination_info(fd, name, expected, *, allow_missing=False):
    try:
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        if expected is not None and not allow_missing:
            raise ValueError('目标文件已移除，请重试') from None
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError('输出目标不是普通文件')
    if expected is None:
        raise WorkspaceFileExists('目标文件已变化，保留原文件，请重试')
    return info


def _file_version(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _verify_destination(fd, name, expected, info):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=fd), 'rb') as stream:
        version = _file_version(info)
        if _file_version(os.fstat(stream.fileno())) != version:
            raise ValueError('目标文件已变化，保留原文件，请重试')
        try:
            _, previous = _copy_and_hash(stream, None, MAX_BYTES)
        except ValueError as exc:
            raise ValueError('目标文件已变化，保留原文件，请重试') from exc
        if previous != expected or _file_version(os.fstat(stream.fileno())) != version:
            raise ValueError('目标文件已变化，保留原文件，请重试')


def _replace_reviewed_destination(fd, name, temporary, current, expected):
    verified_version = None

    def matches(candidate):
        nonlocal verified_version
        info = _destination_info(fd, candidate, expected)
        version = _file_version(info)
        if candidate == name:
            return version == _file_version(current)
        if verified_version is None:
            # Rename changes ctime. Verify content on the displaced inode once,
            # then use its post-rename version to catch writes through open handles.
            if not os.path.samestat(current, info) or current.st_mode != info.st_mode:
                return False
            _verify_destination(fd, candidate, expected, info)
            verified_version = version
        return version == verified_version

    apply_reviewed_file(name, matches, temporary, dir_fd=fd)


def _install_staged_file(fd, temporary, name, *, replace):
    if replace:
        os.replace(temporary, name, src_dir_fd=fd, dst_dir_fd=fd)
    else:
        os.link(temporary, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)


def _copy_snapshot_file(source, folder, name, limit, execute_bits):
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        with _staged_file(fd, mode=0o666) as (temporary, output):
            result = _copy_and_hash(source, output, limit)
            if execute_bits:
                os.fchmod(output.fileno(), 0o644 | execute_bits)
            else:
                try:
                    previous = os.stat(name, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    if stat.S_ISREG(previous.st_mode):
                        os.fchmod(output.fileno(), stat.S_IMODE(previous.st_mode) & 0o777)
            output.flush()
            _install_staged_file(fd, temporary, name, replace=True)
            return result
    finally:
        os.close(fd)


def _publish_snapshot_file(source, root, relative, limit):
    with _publication_target(root, relative) as (fd, name), _staged_file(fd) as (temporary, output):
        size, digest = _copy_and_hash(source, output, limit)
        output.flush()
        os.fsync(output.fileno())
        current = _destination_info(fd, name, digest, allow_missing=True)
        if current is not None:
            _verify_destination(fd, name, digest, current)
        _install_staged_file(fd, temporary, name, replace=current is not None)
        return size, digest


def publish_file(
    root: Path | int,
    relative: str,
    data: bytes | bytearray | BinaryIO,
    *,
    expected: str | None = None,
    before_publish: Callable[[], None] | None = None,
    source_sha256: str | None = None,
    hash_source: bool = False,
) -> PublishedFile:
    with _publication_target(root, relative) as (fd, name):
        current = _destination_info(fd, name, expected)
        with _staged_file(fd) as (temporary, stream):
            if current is not None and isinstance(root, int):
                os.fchmod(stream.fileno(), current.st_mode & 0o777)
            digest = None
            need_digest = hash_source or source_sha256 is not None
            limit = MAX_BYTES if source_sha256 is not None else None
            if isinstance(data, (bytes, bytearray)):
                if need_digest:
                    if limit is not None and len(data) > limit:
                        raise ValueError('本地执行输入超过 64 MiB')
                    digest = hashlib.sha256(data).hexdigest()
                stream.write(data)
            elif need_digest:
                _, digest = _copy_and_hash(data, stream, limit)
            else:
                shutil.copyfileobj(data, stream, length=FILE_COPY_CHUNK)
            if source_sha256 is not None and digest != source_sha256:
                raise ValueError('结果文件已变化，未写回')
            stream.flush()
            os.fsync(stream.fileno())
            published = PublishedFile(stream.tell(), digest)
            if before_publish is not None:
                before_publish()
            if current is None:
                _install_staged_file(fd, temporary, name, replace=False)
            else:
                _replace_reviewed_destination(fd, name, temporary, current, expected)
            return published


def _needs_linux(spec: SandboxSpec) -> bool:
    node_tools = {"node", "nodejs", "npm", "npx"}
    direct = spec.metadata.get("direct_argv")
    command = spec.command
    if direct:
        executable = Path(direct[0]).name
        if executable in node_tools:
            return True
        if executable not in {"bash", "sh", "dash"} or "-c" not in direct[1:]:
            return False
        index = direct.index("-c")
        if index + 1 >= len(direct):
            return False
        command = direct[index + 1]
    try:
        tokens = list(shlex.shlex(command, posix=True, punctuation_chars=True))
    except ValueError:
        return False
    return bool(tokens and tokens[0] in node_tools) or any(
        token and all(symbol in "&;|()" for symbol in token) for token in tokens
    )


class MacOSNativeRuntime:
    async def start_job(self, spec: SandboxSpec) -> SandboxJob:
        global _starting
        if _starting + sum(not j['done'].done() for j in _jobs.values()) >= 2:
            raise RuntimeError('已有两个本地任务，请稍后重试')
        _starting += 1
        try:
            return await self._start_job(spec)
        finally:
            _starting -= 1

    async def _start_job(self, spec: SandboxSpec) -> SandboxJob:
        if sys.platform != 'darwin' or not Path('/usr/bin/sandbox-exec').is_file():
            raise RuntimeError('macOS 原生隔离执行器不可用')
        if spec.network != 'none':
            raise ValueError('本地隔离仅支持断网及受检工作区/技能副本，不接受外部挂载')
        if spec.tool_name not in {'read', 'write', 'edit', 'glob', 'grep'} and spec.env.keys() - {'TALL_WORKSPACE'}:
            raise ValueError('本地执行不接受任意环境变量或代理配置')
        skill_parts = shlex.split(spec.command) if spec.tool_name == 'skill_run' else []
        if spec.tool_name == 'skill_run' and not any(item.startswith('/skill/') for item in skill_parts):
            raise ValueError('技能命令缺少已声明的入口文件')
        skill_source = None
        if spec.tool_name == 'skill_run':
            skill_source = Path(str(spec.metadata.get('desktop_skill_source_dir') or '')).expanduser()
            if not skill_source.is_absolute() or not (skill_source / 'SKILL.md').is_file():
                raise ValueError('技能来源无效')
        # Retain a bounded recent history; published artifacts live in workspace.
        for key in list(_jobs)[:-32]:
            old = _jobs[key]
            if old['done'].done():
                shutil.rmtree(old['root'], ignore_errors=True)
                del _jobs[key]
        from ...server.workdirs import resolve_user_workdir_path, resolve_workspace_context, assert_workspace_active
        owner = {key: str(spec.metadata.get(key) or '') for key in ('tenant_id', 'user_id', 'workspace_id')}
        if not all(owner.values()):
            raise ValueError('本地执行缺少可信工作区身份')
        server_root = os.environ['TCODE_WORKDIR']
        expected = resolve_user_workdir_path(server_root, owner['workspace_id'], tenant_id=owner['tenant_id'], user_id=owner['user_id']).resolve()
        workspace = spec.pathmap.host_workspace.resolve(strict=True)
        backend = spec.metadata.get('desktop_backend')
        shell_tool = spec.tool_name in {'exec', 'bash'}
        container = shell_tool and backend == 'linux'
        native_project = None
        project_file = spec.metadata.get("project_file_input") or ""
        requested_root_id = spec.metadata.get("desktop_root_id")
        managed_artifact = (
            spec.tool_name == "read" and project_file.startswith("artifacts/")
            and not requested_root_id
            and (expected / project_file).is_file()
        )
        session_id = str(spec.metadata.get("session_id") or "")
        if workspace == expected and session_id and not container and not spec.metadata.get("prepared_environment") and not spec.mounts:
            if shell_tool or spec.tool_name in {"read", "write", "edit", "glob", "grep"}:
                from ...server.native_project import load
                native_project = await asyncio.to_thread(
                    load, server_root, resolve_workspace_context(**owner), session_id,
                )
        python_environment = None
        node_mount = None
        image_id = None
        prepared_project = None
        compose = None
        container_runtime = str(spec.metadata.get("desktop_runtime") or "")
        relative_workspace = workspace.relative_to(expected) if workspace.is_relative_to(expected) else None
        registered_workspace = _registered_agent_workspace(
            expected,
            workspace,
            str(spec.metadata.get('session_id') or ''),
        )
        if relative_workspace is None or (
            any(_excluded(part) for part in relative_workspace.parts)
            and not registered_workspace
        ):
            raise ValueError('本地执行工作区与身份不匹配')
        # A registered run declares its own inputs as a read-only mount. Those
        # files are already in the bounded private copy; no host mount is needed.
        inputs = workspace / 'inputs'
        for mount in spec.mounts:
            if not (
                registered_workspace and mount.read_only
                and mount.source.resolve(strict=True) == inputs
                and mount.target == spec.pathmap.container_workspace.rstrip('/') + '/inputs'
            ):
                raise ValueError('本地隔离不接受外部挂载')
        assert_workspace_active(server_root, resolve_workspace_context(**owner))
        environment = spec.metadata.get('prepared_environment')
        if shell_tool and not native_project and not backend and not environment and not spec.mounts and _needs_linux(spec):
            from .desktop_container import desktop_image_id
            try:
                image_id = await desktop_image_id()
            except (OSError, ValueError, TimeoutError):
                pass
            else:
                container = True
        if spec.tool_name in {'exec', 'bash', 'skill_run'} and environment:
            if environment.startswith('linux-compose-'):
                if not container or workspace != expected:
                    raise ValueError('Compose 环境需要当前工作区的 Linux 后端')
                from .compose_environment import compose_environment
                compose = await compose_environment(expected, environment, container_runtime)
                container_runtime, image_id = compose["runtime"], compose["image"]
            elif environment.startswith('linux-setup-'):
                if not container or workspace != expected:
                    raise ValueError('项目初始化环境需要当前工作区的 Linux 后端')
                from .project_setup import project_setup_image
                container_runtime, image_id = await project_setup_image(expected, environment, container_runtime)
                prepared_project = environment
            elif environment.startswith('linux-'):
                if not container:
                    raise ValueError('Linux 环境需要 backend=linux')
                from .container_environment import container_environment
                container_runtime, image_id = await container_environment(expected, environment, container_runtime)
            elif environment.startswith('node-'):
                if not container:
                    raise ValueError('Node.js 环境需要 backend=linux')
                from .desktop_container import desktop_image_id
                from .node_environment import node_packages, node_runtime
                prepared_runtime = node_runtime(expected, environment)
                if container_runtime and container_runtime != prepared_runtime:
                    raise ValueError('Node.js 环境与所选工具链不匹配')
                container_runtime = prepared_runtime
                image_id = await desktop_image_id(container_runtime)
                node_mount = node_packages(expected, environment, image_id)
            else:
                if container:
                    raise ValueError('macOS Python 环境不能加载到 Linux 容器')
                from .python_environment import environment_packages
                python_environment = environment_packages(expected, environment)
        service_ports = spec.metadata.get('service_ports') or []
        if service_ports and (
            not (container or native_project) or spec.tool_name != 'exec' or not isinstance(service_ports, list)
            or len(service_ports) > 4 or not all(type(port) is int and 1 <= port <= 65535 for port in service_ports)
            or not spec.metadata.get('session_id')
        ):
            raise ValueError('无效的本地服务配置')
        relative_cwd = spec.host_cwd.resolve().relative_to(workspace)
        if native_project and spec.host_cwd.is_relative_to(native_project.control_workdir):
            relative_cwd = spec.host_cwd.relative_to(native_project.control_workdir)
        if compose and relative_cwd == Path("."):
            relative_cwd = Path(compose["project"])
            from dataclasses import replace
            spec = replace(spec, container_cwd=(Path("/workspace") / relative_cwd).as_posix())
        identifier = 'native-' + uuid.uuid4().hex
        root = Path(server_root).resolve() / '.tcode/native-jobs' / identifier
        root.mkdir(parents=True, mode=0o700)
        manifest = root.with_suffix('.json')
        with manifest.open('x') as handle:
            os.chmod(manifest, 0o600)
            json.dump(owner, handle)
        work = root / 'work'; work.mkdir()
        setup_links = frozenset()
        # ponytail: bounded whole-workspace copies; use per-operation snapshots
        # when workspaces larger than 64 MiB need native processing.
        try:
            from ...server import project_files, project_roots, workdirs
            from contextlib import nullcontext
            scope = resolve_workspace_context(**owner)
            roots = project_roots.list_roots(server_root, scope) if workspace == expected else []
            bound = next((row for row in roots if row["root_id"] == "primary"), None)
            if native_project and shell_tool and project_roots.explicit_reference(relative_cwd.as_posix()):
                grant, path = project_roots.resolve({"roots": roots, "default_id": "primary"}, relative_cwd.as_posix())
                relative_cwd = (Path(grant["path"]) / path).relative_to(native_project.control_workdir)
            project_shell = bool(roots) and spec.tool_name in {"bash", "exec"}
            if spec.metadata.get("managed_input"):
                if spec.tool_name not in {"read", "glob", "grep"}:
                    raise ValueError("托管输入文件只读")
                bound = None
            if requested_root_id:
                if workspace != expected or spec.tool_name not in {"read","write","edit","glob","grep"}:
                    raise ValueError("项目文件授权不适用于当前任务")
                bound = next((r for r in roots
                              if r["root_id"] == requested_root_id and
                              r["grant_id"] == spec.metadata.get("desktop_grant_id")), None)
                if not bound or (spec.tool_name in {"write","edit"} and bound["access"] != "rw"):
                    raise ValueError("项目目录已解除或不允许写入")
            project_prefix = None
            if native_project and "desktop_relative_path" in spec.metadata:
                relative = Path(spec.metadata["desktop_relative_path"])
                root_path = Path(bound["path"])
                source = Path(native_project.control_workdir)
                if (root_path / relative).is_relative_to(source) and source.is_relative_to(root_path):
                    project_prefix = source.relative_to(root_path)
                else:
                    native_project = None
            if native_project and (managed_artifact or spec.metadata.get("managed_input")):
                bound = None
                hashes = copy_tree(workspace, work, relative_paths={project_file}, managed_workspace=True)
                native_project = None
            elif native_project:
                live = native_project.execution_path
                if shell_tool:
                    from ...server.native_project import changed_paths
                    paths = await asyncio.to_thread(changed_paths, native_project)
                    hashes = copy_tree(live, work, relative_paths=paths)
                else:
                    hashes = {}
                work = live
                bound = None
                project_shell = shell_tool
            elif bound:
                native_project = None
                with project_files.opened(bound, "", directory=True) as fd:
                    selected = spec.metadata.get("project_file_input")
                    hashes = copy_tree(fd, work, relative_paths={selected} if selected else None,
                                       preserve_executable=bool(prepared_project))
            else:
                selected = spec.metadata.get("project_file_input") if spec.metadata.get("managed_input") else None
                if selected and not (workspace / selected).is_file():
                    raise ValueError("找不到托管输入文件，请核对原路径")
                hashes = copy_tree(workspace, work, relative_paths={selected} if selected else None,
                                   preserve_executable=bool(prepared_project),
                                   managed_workspace=workspace == expected)
                if shell_tool and session_id:
                    # Restore recent outputs into this private copy. Read from
                    # the validated snapshot and keep the published paths intact.
                    for key, previous in reversed(_jobs.items()):
                        if (not previous['done'].done() or previous['job'].status != 'completed'
                            or previous['workspace'] != workspace or previous['bound']
                            or previous['native_project'] or any(previous['spec'].metadata.get(field) != value
                                for field, value in {**owner, 'session_id': session_id}.items())):
                            continue
                        prefix = f'artifacts/local/{key}/'
                        for artifact in previous['job'].metadata.get('artifacts', ()):
                            if not artifact.startswith(prefix) or artifact not in hashes:
                                continue
                            relative = artifact.removeprefix(prefix)
                            destination = work / relative
                            if destination.exists() or any((work / parent).is_file() for parent in Path(relative).parents):
                                continue
                            with _open_result(work, artifact) as stream:
                                publish_file(work, relative, stream, source_sha256=hashes[artifact])
                            hashes[relative] = hashes[artifact]
            source_hashes = hashes
            if prepared_project:
                from .project_setup import apply_project_setup
                hashes, setup_links = apply_project_setup(expected, prepared_project, work, hashes)
            if skill_source is not None:
                skill = root / 'skill'; skill.mkdir()
                copy_tree(skill_source, skill)
        except Exception:
            shutil.rmtree(root, ignore_errors=True)
            manifest.unlink(missing_ok=True)
            raise
        (root / 'tmp').mkdir(); (root / 'home').mkdir()
        cwd = work / relative_cwd
        if not cwd.is_dir() or not cwd.resolve().is_relative_to(work):
            shutil.rmtree(root, ignore_errors=True)
            manifest.unlink(missing_ok=True)
            raise ValueError('工作目录未包含在本地任务副本中')
        env = {'PATH': f'{native_python_prefix().resolve()}/bin:/usr/bin:/bin', 'HOME': str(root / 'home'),
               'TMPDIR': str(root / 'tmp'), 'LANG': 'en_US.UTF-8', 'TALL_WORKSPACE': str(work)}
        file_args = None
        if spec.tool_name in {'read', 'write', 'edit', 'glob', 'grep'}:
            env['TCODE_FILE_IO_REQUEST'] = spec.env['TCODE_FILE_IO_REQUEST']
            env['TCODE_FILE_IO_RESPONSE_BYTES'] = str(MAX_OUTPUT)
            if not container:
                from ...tools.sandbox_file_io import _WORKER

                file_args = [str(native_python_executable()), '-I', '-B', '-c', _WORKER]
            if native_project and project_prefix and project_prefix != Path("."):
                env["TCODE_FILE_IO_PROJECT_PREFIX"] = project_prefix.as_posix()
        if native_project and spec.tool_name == "edit":
            env["TCODE_FILE_IO_PRESERVE_INODE"] = "1"
        if native_project and spec.tool_name in {"glob", "grep"}:
            source = Path(native_project.control_workdir)
            grant = next((row for row in roots if source.is_relative_to(row["path"])), None)
            result_root = Path("/workspace")
            if grant:
                alias = "@project" if grant["root_id"] == "primary" else "@roots/" + grant["root_id"]
                result_root = Path(alias) / source.relative_to(grant["path"])
            env["TCODE_FILE_IO_RESULT_ROOT"] = result_root.as_posix()
        environment_reads = (python_environment,) if python_environment else ()
        if python_environment is not None:
            env['PYTHONPATH'] = str(python_environment)
            env['PATH'] = f'{env["PATH"]}:{python_environment / "bin"}'
        command = spec.command
        direct = spec.metadata.get('direct_argv') if spec.tool_name == 'exec' else None
        shell_process = shell_tool and (not direct or Path(direct[0]).name in {'bash', 'sh', 'dash', 'zsh'})
        host_tmp = host_tmp_root() if shell_tool and not container else None
        temp_writes = (host_tmp,) if host_tmp is not None else ()
        cleanup = []
        startup = []
        if container:
            from .desktop_container import container_command
            try:
                if node_mount:
                    from .node_environment import validate_node_project
                    validate_node_project(node_mount, work, hashes)
                compose_options = {}
                if compose:
                    from .compose_environment import compose_job
                    network, startup, cleanup = compose_job(compose, identifier)
                    compose_options = {
                        "compose_network": network, "compose_service": compose["main"],
                        "compose_env": compose["environment"],
                    }
                argv, main_cleanup = container_command(
                    spec, work, identifier, runtime=container_runtime or "default",
                    image_id=image_id, node_mount=node_mount,
                    **compose_options,
                )
                cleanup.insert(0, main_cleanup)
            except Exception:
                shutil.rmtree(root, ignore_errors=True)
                manifest.unlink(missing_ok=True)
                raise
        elif native_project:
            parts = [
                str(work) + item[len("/workspace"):]
                if item == "/workspace" or item.startswith("/workspace/") else item
                for item in direct
            ] if direct else ["/bin/bash", "--noprofile", "--norc", "-c", _NATIVE_SHELL + command]
            if file_args is not None:
                parts = file_args
            argv, project_env = _project_command(root, work, parts, service_ports=service_ports, extra_write=temp_writes)
            env.update(project_env)
        elif spec.tool_name == 'skill_run':
            # SkillRunTool created this with shlex.join; keep every validated
            # argument as data and translate only virtual path prefixes.
            parts = [str(work) + item[len('/workspace'):] if item == '/workspace' or item.startswith('/workspace/')
                     else str(skill) + item[len('/skill'):] if item == '/skill' or item.startswith('/skill/')
                     else item for item in skill_parts]
            runtime_reads = ()
            if parts[0] == 'node':
                node = Path(os.environ.get('TCODE_DESKTOP_NODE', ''))
                if not node.is_absolute() or not node.is_file() or node.parent.name != 'MacOS':
                    raise ValueError('桌面 Node 运行时不可用，请通过 BenchThread 桌面启动后重试')
                node = node.resolve()
                parts[0] = str(node)
                env['ELECTRON_RUN_AS_NODE'] = '1'
                runtime_reads = (node, node.parent.parent / 'Frameworks')
            job_profile = profile(root, read_only=skill, extra_read=(*runtime_reads, *environment_reads))
            argv = ['/usr/bin/sandbox-exec', '-p', job_profile, *parts]
        else:
            job_profile = profile(root, extra_read=environment_reads, extra_write=temp_writes, allow_fork=shell_process)
            if file_args is not None:
                parts = file_args
            elif direct:
                parts = [
                    str(work) + item[len('/workspace'):]
                    if item == '/workspace' or item.startswith('/workspace/') else item
                    for item in direct
                ]
            else:
                parts = ['/bin/bash', '--noprofile', '--norc', '-c', _NATIVE_SHELL + command if shell_tool else command]
            argv = ['/usr/bin/sandbox-exec', '-p', job_profile, *parts]
        if spec.mounts:
            argv[2] += f'\n(deny file-write* (subpath {_literal(work / "inputs")}))'
        proc = await asyncio.create_subprocess_exec(native_python_executable(), '-I', '-S', '-B', '-c', _SUPERVISOR,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env={'PATH': '/usr/bin:/bin', 'LANG': 'en_US.UTF-8'}, close_fds=True, start_new_session=True)
        try:
            assert_workspace_active(server_root, resolve_workspace_context(**owner))
            if not root.is_dir():
                raise ValueError('工作区执行已清理')
        except Exception:
            proc.stdin.close()
            await proc.communicate()
            raise
        execution_timeout = min(3600 if service_ports else 120, max(1, spec.timeout_seconds))
        process_group = not container and (shell_process or bool(native_project))
        proc.stdin.write((json.dumps({'argv': argv, 'cwd': str(cwd), 'root':str(root), 'env': env, 'timeout': execution_timeout,
                                    'startup': startup, 'cleanup': cleanup, 'process_group': process_group}) + '\n').encode())
        await proc.stdin.drain()
        job = SandboxJob(identifier, '', '', command, metadata={'backend': 'desktop-linux' if container else 'macos-seatbelt', 'network': 'disabled', 'single_process': not (container or process_group), 'execution_timeout_seconds': execution_timeout, 'workspace_copy': str(work), **owner})
        if compose:
            job.metadata['network'] = 'internal'
        if service_ports:
            job.metadata['service_ports'] = service_ports
        def publish(relative, data, previous=None, *, source_sha256=None, hash_source=False):
            if native_project:
                return  # The worker already wrote the isolated worktree.
            if bound:
                if (workspace / relative).exists():
                    raise ValueError(f'旧托管工作区存在同名文件 {relative}；请先核对两份文件，未写入')
                return project_files.publish_bound(
                    server_root, scope, bound, relative, data, expected=previous, source_sha256=source_sha256,
                    hash_source=hash_source,
                )
            return publish_file(
                workspace, relative, data, expected=previous, source_sha256=source_sha256, hash_source=hash_source,
            )
        state = {'publish': publish, 'job': job, 'proc': proc, 'stdout': bytearray(), 'stderr': bytearray(), 'exit_code': None,
                 'work': work, 'root': root, 'workspace': workspace, 'hashes': hashes, 'spec': spec, 'bound': bound,
                 'native_project': bool(native_project),
                 'runtime': container_runtime or 'default', 'service_slots': asyncio.Semaphore(4) if service_ports else None}
        async def drain(stream, output):
            while chunk := await stream.read(16384):
                if len(output) + len(chunk) > MAX_OUTPUT:
                    job.metadata['output_truncated'] = True
                output.extend(chunk[:max(0, MAX_OUTPUT-len(output))])
        async def finish():
            await asyncio.gather(drain(proc.stdout, state['stdout']), drain(proc.stderr, state['stderr']), proc.wait())
            state['exit_code'] = proc.returncode
            if proc.returncode == 128 and b'/bin/bash: fork: Operation not permitted' in state['stderr']:
                state['stderr'].extend(
                    '\n当前入口仅支持单进程。桌面端可用 exec 的 command 参数运行需要子进程的 shell 命令。'.encode()
                )
            if job.status == 'running':
                job.status = 'completed' if proc.returncode == 0 else 'timed_out' if proc.returncode == 124 else 'failed'
            if job.status == 'completed':
                try:
                    assert_workspace_active(server_root, resolve_workspace_context(**owner))
                except Exception:
                    job.status = 'failed'
                    state['stderr'].extend('工作区已停用，结果未发布'.encode())
            if job.status == 'completed' and spec.tool_name not in {'read', 'write', 'edit', 'glob', 'grep'}:
                try:
                    exported = root / 'export'; exported.mkdir()
                    paths = await asyncio.to_thread(changed_paths, native_project) if native_project else None
                    result_hashes = copy_tree(work, exported, relative_paths=paths, ignored_setup_links=setup_links)
                    # The input snapshot is not an implicit destination. Also handle a
                    # second folder attached while a single-folder command was running.
                    with workdirs._WORKSPACE_MUTATION_LOCK if project_shell else nullcontext():
                        managed_only = project_shell and (len(roots) > 1 or not bound
                            or len(project_roots.list_roots(server_root, scope)) > 1)
                        if managed_only:
                            assert_workspace_active(server_root, scope)

                            def publish_managed(ref, stream, _, *, source_sha256):
                                return publish_file(
                                    workspace, ref.removeprefix('/workspace/'), stream, source_sha256=source_sha256,
                                )

                            _publish_changes(
                                exported, hashes, result_hashes, publish_managed, job.metadata,
                                f'/workspace/artifacts/local/{identifier}/',
                            )
                            refs = job.metadata['artifacts']
                            if refs:
                                state['stdout'].extend(('\n托管结果（未写回项目目录）：\n' + '\n'.join(refs[:10])).encode())
                        else:
                            removed = (hashes.keys() & source_hashes.keys()) - result_hashes.keys()
                            if bound and any(".devcontainer" not in Path(rel).parts for rel in removed):
                                raise ValueError('本地隔离命令不支持删除或移动项目原文件，未发布改动')
                            _publish_changes(exported, hashes, result_hashes, publish, job.metadata,
                                             '' if bound else f'artifacts/local/{identifier}/', source_hashes)
                            refs = job.metadata['artifacts']
                            if refs and not bound and spec.tool_name in {'exec', 'bash', 'skill_run'}:
                                receipt = '已导出到工作区（交付时使用这些相对路径）：\n' + '\n'.join(refs[:10]) + '\n\n'
                                state['stdout'][:0] = receipt.encode()
                except Exception as exc:
                    job.status = 'failed'
                    state['stderr'].extend(f'\n结果保存失败：{exc}'.encode())
        state['done'] = asyncio.create_task(finish())
        _jobs[identifier] = state
        return job

    async def request_service(
        self, identifier: str, owner: dict[str, str], port: int, path: str,
    ) -> tuple[int, str, bytes]:
        from ...server.workdirs import assert_workspace_active, resolve_workspace_context
        from .desktop_container import request_container_http

        state = _jobs.get(identifier)
        identity = {key: owner.get(key) for key in ('tenant_id', 'user_id', 'workspace_id')}
        if not state or not all(identity.values()) or not owner.get('session_id'):
            raise ValueError('当前会话没有此沙箱服务')
        job = state['job']
        if (
            any(job.metadata.get(key) != value for key, value in identity.items())
            or state['spec'].metadata.get('session_id') != owner['session_id']
        ):
            raise ValueError('当前会话没有此沙箱服务')
        if port not in job.metadata.get('service_ports', ()):
            raise ValueError(
                f'未声明沙箱服务端口 {port}。使用 exec(wait=false, service_ports=[{port}]) '
                '启动服务，再用 process.request 生成桌面预览。无需把端口发布到宿主机。'
            )
        if state['service_slots'].locked():
            raise ValueError('沙箱服务繁忙，请稍后再试')
        async with state['service_slots']:
            if job.status != 'running' or state['done'].done() or state['proc'].stdin.is_closing():
                raise ValueError('沙箱服务已停止')
            assert_workspace_active(os.environ['TCODE_WORKDIR'], resolve_workspace_context(**identity))
            if state["native_project"]:
                result = await asyncio.to_thread(_request_native_service, state["proc"].pid, port, path)
            else:
                result = await request_container_http(identifier, state['runtime'], port, path)
            assert_workspace_active(os.environ['TCODE_WORKDIR'], resolve_workspace_context(**identity))
            if job.status != 'running' or state['proc'].stdin.is_closing():
                raise ValueError('沙箱服务已停止')
            return result

    async def job_status(self, job: SandboxJob | str) -> SandboxJobStatus:
        key = job if isinstance(job, str) else job.sandbox_job_id
        state = _jobs.get(key)
        if not state:
            return SandboxJobStatus(key, '', '', 'failed', error='本地进程已中断，不能跨重启恢复进程')
        value = state['job']
        return SandboxJobStatus(key, '', '', value.status, exit_code=state['exit_code'],
                                output=(state['stdout']+state['stderr']).decode(errors='replace'), metadata=value.metadata)

    async def job_output(self, job: SandboxJob | str, lines: int = 200) -> str:
        return '\n'.join((await self.job_status(job)).output.splitlines()[-max(1, lines):])

    async def terminate_job(self, job: SandboxJob | str) -> SandboxJobStatus:
        key = job if isinstance(job, str) else job.sandbox_job_id
        state = _jobs.get(key)
        if state and not state['done'].done():
            state['job'].status = 'terminated'
            state['proc'].stdin.close()  # EOF asks the supervisor to stop the job.
            await asyncio.wait_for(asyncio.shield(state['done']), 15 if state['job'].metadata.get('backend') == 'desktop-linux' else 5)
        return await self.job_status(job)

    async def run_once(self, spec: SandboxSpec) -> SandboxResult:
        job = await self.start_job(spec)
        state = _jobs[job.sandbox_job_id]
        try:
            await asyncio.shield(state['done'])
        except asyncio.CancelledError:
            await self.terminate_job(job)
            raise
        return SandboxResult(job.status, state['exit_code'], state['stdout'].decode(errors='replace'),
                             state['stderr'].decode(errors='replace'), sandbox_job_id=job.sandbox_job_id, metadata=job.metadata)

    async def list_persistent_runtimes(self, *, tenant_id='', user_id='', workspace_id='') -> list[dict]:
        owner = dict(tenant_id=tenant_id, user_id=user_id, workspace_id=workspace_id)
        return [{'runtime_id':key, 'backend':'macos-seatbelt', 'active_jobs':int(not value['done'].done()),
                 'status':value['job'].status, **{field:value['job'].metadata[field] for field in owner}}
                for key,value in _jobs.items() if all(not wanted or value['job'].metadata.get(field)==wanted for field,wanted in owner.items())]

    async def manage_persistent_runtime(self, runtime_id, action, *, owner=None, force=False, purge_data=False):
        state = _jobs.get(runtime_id)
        if not state or not owner or not all(state['job'].metadata.get(k)==v for k,v in owner.items()):
            raise ValueError('本地执行不存在或不属于当前用户')
        if action not in {'stop', 'delete'}:
            raise ValueError('原生执行不支持持久容器或恢复进程')
        await self.terminate_job(runtime_id)
        if action == 'delete':
            shutil.rmtree(state['root'])
            state['root'].with_suffix('.json').unlink(missing_ok=True)
            del _jobs[runtime_id]
        return {'status':'stopped' if action=='stop' else 'deleted', 'runtime_id':runtime_id}

    async def cleanup_workspace(self, *, tenant_id, user_id, workspace_id, purge_data=False):
        owner = dict(tenant_id=tenant_id, user_id=user_id, workspace_id=workspace_id)
        if not all(owner.values()):
            raise ValueError('本地执行清理缺少工作区身份')
        for key,state in list(_jobs.items()):
            if all(state['job'].metadata.get(k)==v for k,v in owner.items()):
                await self.terminate_job(key)
        if purge_data:
            from ...server.workdirs import resolve_user_workdir_path
            from .container_environment import purge_container_environments
            server_root = os.environ['TCODE_WORKDIR']
            workspace = resolve_user_workdir_path(server_root, workspace_id, tenant_id=tenant_id, user_id=user_id)
            await purge_container_environments(workspace.resolve())
            directory = Path(server_root).resolve() / '.tcode/native-jobs'
            for manifest in directory.glob('native-*.json'):
                if len(manifest.stem) != 39 or any(c not in '0123456789abcdef' for c in manifest.stem[7:]):
                    continue
                if json.loads(manifest.read_text()) == owner:
                    root = manifest.with_suffix('')
                    if root.exists(): shutil.rmtree(root)
                    manifest.unlink()
                    _jobs.pop(manifest.stem, None)
        return {'status':'cleaned', **owner, 'runtime_data_purged':bool(purge_data)}

    async def restore_workspace(self, *, tenant_id, user_id, workspace_id):
        if not all((tenant_id, user_id, workspace_id)):
            raise ValueError('工作区身份不能为空')
        return {'status':'active', 'tenant_id':tenant_id, 'user_id':user_id, 'workspace_id':workspace_id}


async def stop_native_jobs() -> None:
    runtime = MacOSNativeRuntime()
    await asyncio.gather(*(runtime.terminate_job(key) for key, state in list(_jobs.items()) if not state['done'].done()))
