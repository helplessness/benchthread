"""Shared Tracker service-token file handling for separately started processes."""

from __future__ import annotations

import argparse
import os
import secrets
import stat
from pathlib import Path
from typing import Mapping, MutableMapping

from ..atomic_storage import atomic_write_text, file_transaction


TOKEN_ENV = "TCODE_TRACKER_API_TOKEN"
TOKEN_FILE_ENV = "TCODE_TRACKER_API_TOKEN_FILE"
DEFAULT_TOKEN_FILE = Path("tmp") / "tracker-api.token"


def resolve_tracker_token_file(
    environment: Mapping[str, str] | None = None,
) -> Path:
    env = environment if environment is not None else os.environ
    configured = str(env.get(TOKEN_FILE_ENV, "") or "").strip()
    path = Path(configured).expanduser() if configured else DEFAULT_TOKEN_FILE
    if not path.is_absolute():
        configured_root = str(
            env.get("TCODE_CONFIG_ROOT") or env.get("TCODE_WORKDIR") or ""
        ).strip()
        base = Path(configured_root).expanduser() if configured_root else Path.cwd()
        path = base / path
    # Keep the final path component intact so the file check can reject symlinks.
    return path.parent.resolve() / path.name


def _read_token_file(path: Path) -> str:
    try:
        file_stat = path.lstat()
    except FileNotFoundError:
        return ""
    if stat.S_ISLNK(file_stat.st_mode) or not stat.S_ISREG(file_stat.st_mode):
        raise RuntimeError(f"tracker token path must be a regular file: {path}")
    token = path.read_text(encoding="utf-8").strip()
    if not token:
        raise RuntimeError(f"tracker token file is empty: {path}")
    return token


def read_tracker_token(
    environment: Mapping[str, str] | None = None,
) -> str:
    env = environment if environment is not None else os.environ
    token = str(env.get(TOKEN_ENV, "") or "").strip()
    if token:
        return token
    return _read_token_file(resolve_tracker_token_file(env))


def ensure_tracker_token(
    environment: MutableMapping[str, str] | None = None,
) -> str:
    env = environment if environment is not None else os.environ
    path = resolve_tracker_token_file(env)
    configured = str(env.get(TOKEN_ENV, "") or "").strip()
    with file_transaction(path):
        existing = _read_token_file(path)
        token = configured or existing or secrets.token_urlsafe(32)
        if token != existing:
            atomic_write_text(path, token + "\n", mode=0o600)
    env[TOKEN_ENV] = token
    env[TOKEN_FILE_ENV] = path.as_posix()
    return token


def _main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("ensure", "read"))
    args = parser.parse_args()
    token = ensure_tracker_token() if args.action == "ensure" else read_tracker_token()
    if not token:
        return 1
    print(token)
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
