"""Cross-process locking and crash-safe publication for local stores."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile

from .file_lock import lock_state_file as lock_file, unlock_file


@contextmanager
def file_transaction(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(path) + ".lock", "a", encoding="utf-8") as lock:
        lock_file(lock)
        try:
            yield
        finally:
            unlock_file(lock)


@contextmanager
def atomic_output(path, *, binary=False, mode=None):
    """Stream a replacement beside its destination and publish after a successful write."""
    path = Path(path)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        options = {} if binary else {"encoding": "utf-8"}
        with os.fdopen(descriptor, "wb" if binary else "w", **options) as stream:
            if mode is not None:
                os.chmod(temporary, mode)
            yield stream
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def atomic_write_json(path, data, *, trailing_newline=False, sort_keys=False):
    with atomic_output(path) as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2, sort_keys=sort_keys)
        if trailing_newline:
            stream.write("\n")


def atomic_write_text(path, text, *, mode=None):
    with atomic_output(path, mode=mode) as stream:
        stream.write(text)
