"""Small host boundary for phone configuration, secrets and the connector cache."""
from __future__ import annotations

import os
from pathlib import Path
import platform
import stat

from ...maintenance.paths import Blocked, ensure_private, uid
from .access import require


def _base(name: str, fallback: Path) -> Path:
    candidate = Path(os.environ.get(name, ""))
    return candidate if candidate.is_absolute() else fallback


def paths(system=None) -> tuple[Path, Path]:
    """Always keep the historical macOS names, including the capitalisation."""
    system = system or platform.system()
    home = Path.home()
    if system == "Darwin":
        return home / "Library/Application Support/BenchThread/mobile", home / "Library/Caches/TCode/mobile-connectors"
    if system == "Windows":
        base = _base("LOCALAPPDATA", home / "AppData/Local")
        return base / "BenchThread/mobile", base / "TCode/Cache/mobile-connectors"
    require(system == "Linux", 409, "暂不支持此系统的移动访问")
    return (_base("XDG_CONFIG_HOME", home / ".config") / "benchthread/mobile",
            _base("XDG_CACHE_HOME", home / ".cache") / "tcode/mobile-connectors")


def protected(path: Path, info, *, public=False) -> bool:
    """Check ownership and reject writable aliases, including NTFS reparse points."""
    if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return False
    if os.name == "nt":
        from .windows_acl import windows_private
        try:
            return windows_private(path, public=public)
        except ImportError:
            raise Blocked("mobile_windows_requires_pywin32") from None
    return info.st_uid == uid() and not info.st_mode & (0o022 if public else 0o077)


def private_file(path: Path, *, public=False) -> bool:
    info = path.lstat()
    return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            and protected(path, info, public=public))


def private_directory(path: Path, *, create=False):
    ensure_private(path, create=create)
    if os.name == "nt" and not protected(path, path.lstat()):
        raise Blocked("unsafe_mobile_directory")


def check_record(path: Path):
    """Before restoring grants, check the protection of the actual record too."""
    if os.path.lexists(path) and not private_file(path):
        raise Blocked("unsafe_mobile_record")
