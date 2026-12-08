"""Temporary path permissions shared by desktop preflight and Seatbelt."""

import os
from pathlib import Path, PurePosixPath


def host_tmp_root() -> Path | None:
    if os.environ.get("TCODE_DESKTOP_ALLOW_HOST_TMP") == "1":
        return Path("/private/tmp")
    return None


def private_tmp_path(path: str) -> bool | None:
    """Return whether a TMPDIR reference stays inside its directory."""
    parts = PurePosixPath(path).parts
    if parts and parts[0] in {"$TMPDIR", "${TMPDIR}"}:
        return ".." not in parts
    return None
