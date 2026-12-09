"""Compatibility imports for previously configured source scripts."""

import os
from pathlib import Path

from tcode_agent.runtime.env_file import load_env_file, resolve_env_path

__all__ = ["load_env_file", "load_process_env_file", "resolve_env_path"]


def load_process_env_file(env_file: str | Path) -> None:
    if os.environ.get("TCODE_DESKTOP_MANAGED") != "1":
        load_env_file(os.environ, env_file)
