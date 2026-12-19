"""Check paths and completeness using host read receipts, without reopening any files."""
from __future__ import annotations

import re
from pathlib import Path

MAX_MATERIAL = 12_000
_SUFFIX = re.compile(r"\.(?:csv|tsv|jsonl?|txt|md|log|py|js|ts|sql)(?![a-z0-9])", re.IGNORECASE)
_OTHER_FILE = re.compile(r"\.[a-z][a-z0-9]{0,10}(?![a-z0-9])", re.IGNORECASE)


def extra_goal_context(goal):
    """An empty sticky selection carries no additional material."""
    if any(goal.get(k) for k in ("files", "batches", "experiment", "guidance")):
        return True
    for key, field in (("wiki_context", "page"), ("research_context", "assets")):
        context = goal.get(key)
        if context and (not isinstance(context, dict) or context.get(field)):
            return True
    return False


def _workspace_path(root, path, meta):
    """Map the sandbox mount using the host receipt. Never open a model-supplied path."""
    mount = Path("/workspace")
    if not path.name or ".." in path.parts:
        return None
    if path.is_relative_to(root):
        relative = path.relative_to(root)
    elif path.is_relative_to(mount):
        relative = path.relative_to(mount)
        if meta.get("sandbox") is not True or not meta.get("host_path") or not meta.get("container_path"):
            return None
    elif path.is_absolute():
        return None
    else:
        relative = path
    if not relative.name or any(part.startswith(".") for part in relative.parts):
        return None
    if "host_path" in meta and Path(str(meta["host_path"])) != root / relative:
        return None
    if "container_path" in meta and Path(str(meta["container_path"])) != mount / relative:
        return None
    return relative


def local_receipt_path(root, call):
    """Only compare paths bound to this workspace by the tool receipt."""
    raw = (call.arguments or {}).get("filePath")
    meta = call.metadata or {}
    if (not isinstance(raw, str) or not raw or "://" in raw or "\x00" in raw or meta.get("external_directory")
            or (meta.get("sandbox") and not (meta.get("container_path") and meta.get("host_path")))):
        return None
    return _workspace_path(root, Path(raw), meta)


def written_since_failed_read(workdir, read, change):
    """A new version of the same local file invalidates a prior read failure only."""
    from ..learning.observations import receipt_state

    if (not workdir or read.tool_name != "read" or change.tool_name not in {"write", "edit", "multiedit"}
            or receipt_state(read) != "error" or receipt_state(change) != "completed"):
        return False
    try:
        root = Path(workdir).resolve()
    except (OSError, RuntimeError, ValueError):
        return False

    failed_path = local_receipt_path(root, read)
    return bool(failed_path and failed_path == local_receipt_path(root, change))


def _named_file(root, relative, sandbox):
    """Match only a named path, never a substring of a different requested file."""
    # For a non-ASCII file name require an actual delimiter to its left.
    left = r"(?<![A-Za-z0-9_./\\-])" if relative.as_posix().isascii() else r"(?<![\w./\\-])"
    mount = "|/workspace/" if sandbox else ""
    prefix = rf"(?:\./|{re.escape(root.as_posix())}/{mount})?"
    return re.compile(left + prefix + re.escape(relative.as_posix()) + r"(?![A-Za-z0-9_/\\-]|\.[A-Za-z0-9_])")


def partial_read(call):
    meta = call.metadata or {}
    args = call.arguments or {}
    incomplete = ("prefixOmitted", "hasMore", "truncated", "lineLimitTruncated", "columnOffset",
                  "charTruncated", "partialLineTruncated")
    return (getattr(call, "truncated", False) or any(meta.get(k) for k in incomplete)
            or bool(args.get("columnOffset")) or args.get("offset", 1) not in (None, 0, 1)
            or meta.get("offset", 1) not in (None, 0, 1))


class NamedReads:
    """Only a complete set of explicitly named, unambiguous, in-workspace reads qualifies."""

    def __init__(self, root: Path, query: str):
        self.root = root
        self.query = query
        self.names: dict[str, re.Pattern] = {}

    def add(self, call):
        meta = call.metadata or {}
        sandbox = meta.get("sandbox") is True
        # Strict sandbox reads expose the two cursors and truncation instead of a line count.
        whole = (all(meta.get(k) is False for k in ("prefixOmitted", "hasMore", "truncated"))
                 if sandbox else meta.get("totalLinesKnown") is True)
        if not whole or partial_read(call) or meta.get("external_directory"):
            return None
        path = _workspace_path(self.root, Path(str((call.arguments or {}).get("filePath") or "")), meta)
        if not path or not _SUFFIX.fullmatch(path.suffix):
            return None
        pattern = _named_file(self.root, path, sandbox)
        if not pattern.search(self.query) or (path.name in self.names and self.names[path.name] != pattern):
            return None
        self.names[path.name] = pattern
        return path.name

    def complete(self):
        if not 1 <= len(self.names) <= 4:
            return False
        remaining = self.query
        for pattern in self.names.values():
            remaining = pattern.sub("", remaining)
        # A named unsupported attachment must not be silently dropped either.
        return not _OTHER_FILE.search(remaining)
