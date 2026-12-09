"""Write the disposable JSON issue store consumed by Symphony."""

import json
import os
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..file_lock import lock_file, unlock_file

_HEADER_START = '{"_projection": '
_ISSUES_START = ', "issues": [\n'


@contextmanager
def issue_projection_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(f".{path.name}.lock")
    with lock_path.open("a+b") as guard:
        lock_file(guard)
        try:
            yield
        finally:
            unlock_file(guard)


def read_issue_projection(path: Path, *, sidecar_only: bool = False) -> Iterator[dict[str, Any]]:
    try:
        stream = path.open(encoding="utf-8")
    except FileNotFoundError:
        return
    with stream:
        try:
            header = stream.readline()
            if header.startswith(_HEADER_START) and header.endswith(_ISSUES_START):
                metadata = json.loads(header[len(_HEADER_START):-len(_ISSUES_START)])
                if sidecar_only and isinstance(metadata, dict) and metadata.get("sidecar_issues") is False:
                    return
                for line in stream:
                    line = line.strip().removesuffix(",")
                    if line == "]}":
                        break
                    if not line:
                        continue
                    if sidecar_only and '"_tracker_projection":' not in line:
                        continue
                    issue = json.loads(line)
                    if isinstance(issue, dict) and (not sidecar_only or "_tracker_projection" in issue):
                        yield issue
                return

            # Older versions wrote pretty-printed JSON and manual inboxes can use any layout.
            stream.seek(0)
            payload = json.load(stream)
        except (UnicodeError, json.JSONDecodeError):
            return
    issues = payload.get("issues") if isinstance(payload, dict) else payload
    if isinstance(issues, list):
        for issue in issues:
            if isinstance(issue, dict) and (not sidecar_only or "_tracker_projection" in issue):
                yield issue


def write_issue_projection(
    path: Path, issues: Iterable[dict[str, Any]], *, sidecar_issues: bool = False,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    metadata = {
        "source": "shared_tracker.sqlite",
        "version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "authoritative": False,
        "sidecar_issues": sidecar_issues,
    }
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            stream.write(_HEADER_START)
            stream.write(json.dumps(metadata))
            stream.write(_ISSUES_START)
            separator = ""
            for issue in issues:
                stream.write(separator)
                stream.write(json.dumps(issue, ensure_ascii=False, separators=(",", ":")))
                separator = ",\n"
            stream.write("\n]}\n")
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
