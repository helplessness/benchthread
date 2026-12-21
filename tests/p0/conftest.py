"""Each acceptance example owns its home, data, control and temp directories."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.fixture
def station(tmp_path, monkeypatch):
    for key in tuple(os.environ):
        if key.startswith(("TCODE_", "AGENT_", "OPENAI_", "ANTHROPIC_")):
            monkeypatch.delenv(key)
    home = tmp_path.resolve()
    root = home / "site"
    (home / "tmp").mkdir()
    for key, value in {
        "HOME": home, "USERPROFILE": home, "TMPDIR": home / "tmp",
        "TCODE_WORKDIR": root, "TCODE_ENV_FILE": os.devnull,
        "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1",
    }.items():
        monkeypatch.setenv(key, str(value))
    return root


@pytest.fixture
def child(station):
    """Match the interpreter's import path even in a clean checkout without a venv."""
    allowed = {"HOME", "USERPROFILE", "TMPDIR", "TMP", "TEMP", "PATH", "SYSTEMROOT",
               "LANG", "VIRTUAL_ENV", "PYTHONDONTWRITEBYTECODE", "PYTHONNOUSERSITE"}
    project = Path(__file__).resolve().parents[2]
    paths = list(dict.fromkeys([str(project)] + [p for p in sys.path if p and Path(p).is_dir()]))

    def run(*args, code=None, env=None, expect=0, timeout=35, cwd=None, observe=None, **options):
        values = {k: v for k, v in os.environ.items() if k in allowed or k.startswith("TCODE_")}
        values["PYTHONPATH"] = os.pathsep.join(([str(observe)] if observe else []) + paths)
        values.update(env or {})
        if code is not None:
            args = (sys.executable, "-B", "-c", code, *args)
        elif args[0] == "-m":
            args = (sys.executable, "-B", *args)
        result = subprocess.run(
            args, text=True, capture_output=True, env=values,
            input="", cwd=cwd or project, timeout=timeout, **options,
        )
        if expect is not None:
            assert result.returncode == expect, (
                result.returncode, result.stdout[-1500:], result.stderr[-2500:],
            )
        return result
    return run
