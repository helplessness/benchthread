"""Local-only service sockets. A private pathname is not an action grant."""
from __future__ import annotations

import asyncio
import os
import socket
import stat
import struct
import sys
import tempfile
from pathlib import Path


def socket_directory() -> Path:
    if os.name != "posix" or not hasattr(socket, "AF_UNIX"):
        raise RuntimeError("Local IPC unavailable on this platform")
    base = Path(tempfile.gettempdir()).resolve(strict=True)
    if len(os.fsencode(base)) + 30 >= 104:
        base = Path("/tmp").resolve(strict=True)
    info = base.stat()
    if (info.st_uid not in {0, os.geteuid()} or
            info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX):
        raise PermissionError("Unsafe temporary directory")
    return Path(tempfile.mkdtemp(dir=base, prefix="tc-"))


def socket_identity(path: Path) -> tuple:
    directory = path.parent.lstat()
    node = path.lstat()
    if (path.resolve() != path or not stat.S_ISSOCK(node.st_mode) or node.st_nlink != 1
            or not stat.S_ISDIR(directory.st_mode)
            or node.st_uid != os.geteuid() or directory.st_uid != os.geteuid()
            or stat.S_IMODE(directory.st_mode) != 0o700
            or stat.S_IMODE(node.st_mode) != 0o600):
        raise PermissionError("Untrusted local bridge")
    return directory.st_dev, directory.st_ino, node.st_dev, node.st_ino


def check_peer(writer: asyncio.StreamWriter) -> None:
    sock = writer.get_extra_info("socket")
    if sock is None or sock.family != socket.AF_UNIX:
        raise PermissionError("Local peer required")
    if hasattr(socket, "SO_PEERCRED") and sys.platform.startswith("linux"):
        _, uid, _ = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    elif sys.platform == "darwin" or "bsd" in sys.platform:
        import ctypes
        user = ctypes.c_uint()
        group = ctypes.c_uint()
        if ctypes.CDLL(None).getpeereid(sock.fileno(), ctypes.byref(user), ctypes.byref(group)):
            raise PermissionError("Cannot verify local peer")
        uid = user.value
    else:
        raise PermissionError("Local peer verification unavailable")
    if uid != os.geteuid():
        raise PermissionError("Unexpected local peer")


async def connect_local(name: str, **options):
    path = Path(name)
    if not path.is_absolute() or len(os.fsencode(path)) >= 104:
        raise PermissionError("Invalid local bridge address")
    before = socket_identity(path)
    reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(name, **options), 3)
    try:
        check_peer(writer)
        if socket_identity(path) != before:
            raise PermissionError("Local bridge changed")
        return reader, writer
    except BaseException:
        writer.close()
        raise
