"""Select the interpreter used by native desktop sandbox jobs."""

import subprocess
import sys
from functools import lru_cache
from pathlib import Path


def native_python_prefix() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / "native-python"
    return Path(sys.prefix)


def native_python_executable() -> Path:
    if getattr(sys, "frozen", False):
        return native_python_prefix() / "bin" / "python3"
    return Path(sys.executable)


@lru_cache(maxsize=1)
def native_python_version(executable: Path) -> str:
    """Read the installed interpreter's version once per backend process."""
    version = subprocess.check_output(
        [str(executable), "-I", "-S", "-B", "--version"],
        text=True,
        timeout=5,
    )
    return version.removeprefix("Python ").strip()
