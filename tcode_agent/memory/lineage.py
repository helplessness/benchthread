"""Local memory revisions. Only the active store publishes a prepared revision."""
from __future__ import annotations

import hashlib
import json
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from uuid import uuid4

from .. import desktop_scope
from ..atomic_storage import file_transaction
from ..maintenance.paths import Blocked, digest, read_json, write_json
from .indexing import persistent_memory_record

_transfer = ContextVar("memory_transfer", default=None)


def root(workdir):
    if desktop_scope.managed():
        desktop_scope.scope(workdir)
    return workdir or os.getcwd()


def scope_key(key):
    if desktop_scope.managed():
        desktop_scope.require(isinstance(key, str) and key.strip() and "/" not in key and "\\" not in key)
        # ':' and '__' are different scope identifiers even on insensitive volumes.
        return digest(key)
    return str(key or "").replace(":", "__")


def _history(workdir):
    return desktop_scope.checked(Path(workdir) / ".tcode/memory.history")


def _payload(entry):
    data = persistent_memory_record(entry)
    data.pop("revision_ref", None)
    return data


def _file(base, key):
    desktop_scope.require(re.fullmatch("[a-f0-9]{64}", key or ""), "invalid_memory_revision")
    return desktop_scope.checked(base / (key + ".json"))


def _read(base, ref, owner, cache):
    if ref in cache:
        return cache[ref]
    path = _file(base, ref)
    row = read_json(path)
    desktop_scope.require(digest(row) == ref and row["owner"] == owner, "memory_scope_changed")
    if (base / ("deleted-" + digest([row["scope"], row["id"]]))).exists():
        raise desktop_scope.Unavailable("memory_deleted")
    if row.get("archive"):
        original = base.parent.parent / row["scope"]
        archive = desktop_scope.checked(Path(str(original) + ".archive") / (row["archive"] + ".json"))
        content = read_json(archive)
        actual = hashlib.sha256(json.dumps(content, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        desktop_scope.require(actual == row["archive"] and content["id"] == row["id"])
    for parent in row["parents"]:
        linked = _read(base, parent["revision"], owner, cache)
        desktop_scope.require(linked["id"] == parent["id"] and linked["scope"] == parent["scope"])
    cache[ref] = row
    return row


def trace(workdir, revision):
    """Internal, owner-checked lookup. No memory bodies go to logs or audit."""
    owner = desktop_scope.scope(workdir)
    return _read(_history(workdir), revision, owner, {})


def _record(workdir, key, entry, kind, parents=(), *, operation=None, archive=""):
    owner = desktop_scope.scope(workdir)
    base = _history(workdir)
    base.mkdir(exist_ok=True, mode=0o700)
    links = []
    for parent in parents:
        original = _read(base, parent, owner, {})
        links.append(dict(id=original["id"], scope=original["scope"], revision=parent))
    if kind in {"merge", "archive"}:
        desktop_scope.require(links and all(link["scope"] == key for link in links))
    row = dict(id=entry.id, owner=owner, scope=key, kind=kind, body=_payload(entry),
               operation=operation or uuid4().hex, parents=links, archive=archive)
    ref = digest(row)
    write_json(_file(base, ref), row)
    entry.revision_ref = ref
    return entry


def bind(entry, path, workdir, *, transfer=None):
    if desktop_scope.managed():
        key = Path(path).relative_to(workdir).as_posix()
        if transfer:
            desktop_scope.require(key == transfer["to"])
            entry.id = transfer["target"]
            _record(workdir, key, entry, transfer["kind"], (transfer["revision"],),
                    operation=transfer["operation"])
        else:
            _record(workdir, key, entry, "original")
    return entry


def merge(output, left, right, workdir):
    if desktop_scope.managed():
        source = trace(workdir, left.revision_ref)
        _record(workdir, source["scope"], output, "merge", (left.revision_ref, right.revision_ref))
    return output


def archive(source, preview, path, digest_value, kind):
    if desktop_scope.managed():
        workdir = Path(path).parents[1 if kind == "global" else 2]
        key = Path(path).relative_to(workdir).as_posix()
        _record(workdir, key, preview, "archive", (source.revision_ref,), archive=digest_value)
    return preview


def visible(entries, path, workdir, *, strict=False):
    if not desktop_scope.managed():
        return entries
    owner = desktop_scope.scope(workdir)
    key = Path(path).relative_to(workdir).as_posix()
    base, cache, result = _history(workdir), {}, []
    for entry in entries:
        try:
            row = _read(base, entry.revision_ref, owner, cache)
            desktop_scope.require(row["scope"] == key and row["body"] == _payload(entry))
        except (Blocked, OSError, KeyError, TypeError, ValueError, RecursionError) as exc:
            if strict:
                raise desktop_scope.Unavailable("memory_source_unavailable") from exc
            continue
        result.append(entry)
    return result


def revoke(workdir, path, memory_id):
    if not desktop_scope.managed():
        return
    key = Path(path).relative_to(workdir).as_posix()
    active = _transfer.get()
    if active and active["from"] == key and active["source"] == memory_id:
        return  # A verified move only hides the old copy.
    desktop_scope.scope(workdir)
    base = _history(workdir)
    base.mkdir(exist_ok=True, mode=0o700)
    write_json(base / ("deleted-" + digest([key, memory_id])), {"deleted": True})


def cleanup(workdir, path):
    if not desktop_scope.managed():
        return
    key = Path(path).relative_to(workdir).as_posix()
    base = _history(workdir)
    for item in base.glob("*.json"):
        if re.fullmatch("[a-f0-9]{64}", item.stem):
            row = read_json(item)
            desktop_scope.require(digest(row) == item.stem)
            if row["scope"] == key:
                revoke(workdir, path, row["id"])


@contextmanager
def _moving(receipt):
    token = _transfer.set(receipt)
    try:
        yield
    finally:
        _transfer.reset(token)


def promote(service, origin, target, source_id, operation, move, put):
    """Resume after publication by looking up the original target, never by text."""
    workdir = service.workdir
    owner = desktop_scope.scope(workdir)
    base = _history(workdir)
    base.mkdir(exist_ok=True, mode=0o700)
    key = lambda loc: service._scope_path(*loc).relative_to(workdir).as_posix()
    intent = {"from": key(origin), "to": key(target), "source": source_id, "owner": owner,
              "operation": operation, "kind": "move" if move else "promote" if target[0] == "global" else "copy"}
    desktop_scope.require(origin != target and 0 < len(operation) <= 128)
    action = desktop_scope.checked(base / ("op-" + digest(operation) + ".json"))
    with file_transaction(action):
        original = service._get_raw(*origin, source_id)
        if action.is_file():
            receipt = read_json(action)
            desktop_scope.require(all(receipt[k] == v for k, v in intent.items()), "memory_operation_conflict")
        else:
            if original is None:
                raise KeyError("memory not found")
            receipt = {**intent, "target": str(uuid4()), "revision": original.revision_ref}
            write_json(action, receipt)
        if receipt.get("done"):
            return receipt["target"]
        if original:
            desktop_scope.require(original.revision_ref == receipt["revision"], "memory_revision_changed")
        prior = service._get_raw(*target, receipt["target"])
        if prior is None:
            desktop_scope.require(original is not None and not receipt.get("published"))
            put(original, receipt)
            prior = service._get_raw(*target, receipt["target"])
        desktop_scope.require(prior and trace(workdir, prior.revision_ref)["operation"] == operation,
                              "memory_target_unavailable")
        write_json(action, {**receipt, "published": True})
        if move and original:
            with _moving(receipt):
                desktop_scope.require(service._delete_raw(*origin, source_id))
        write_json(action, {**receipt, "done": True})
        return receipt["target"]
