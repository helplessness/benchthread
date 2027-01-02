"""Local memory revisions. Only the active store publishes a prepared revision."""
from __future__ import annotations

import hashlib
import json
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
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


def revision(entry):
    """Standalone stores use the canonical snapshot as an optimistic version."""
    return entry.revision_ref or digest(_payload(entry))


def _now():
    return datetime.now(timezone.utc)


def _expiry(value):
    try:
        if not isinstance(value, str):
            raise ValueError
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is not None:
            return stamp.astimezone(timezone.utc)
    except (OverflowError, ValueError):
        pass
    raise ValueError("expires_at must be an ISO 8601 timestamp with a timezone")


def normalize_expiry(value):
    if value is None or value == "":
        return ""
    stamp = _expiry(value)
    if stamp <= _now():
        raise ValueError("expires_at must be in the future")
    return stamp.isoformat().replace("+00:00", "Z")


def _expired(value):
    return bool(value) and _expiry(value) <= _now()


def prepare_edit(entries, entry, change, *, path, workdir):
    """Compare and replace inside the same lock used to publish the new entry."""
    if not change:
        return None
    matches = [e for e in entries if e.id == change["id"]]
    if len(matches) != 1 or revision(matches[0]) != change["expected_revision"]:
        raise ValueError("memory_revision_changed")
    previous = matches[0]
    entry.id = previous.id
    entry.updated_at = _now().isoformat().replace("+00:00", "Z")
    entry.created_at = previous.created_at
    entry.previous_revision = change["expected_revision"]
    entry.idempotency_digests = idempotency_keys(previous)
    if change["keep_tags"]:
        # Byte-budget previews can truncate or omit the original tags.
        stored = source_body(workdir, previous, path)
        entry.tags = [t for t in stored.get("tags", []) if not str(t).startswith("tcode:idempotency:")]
        from .levels import build_l1_overview
        from .retriever import build_search_text
        from .schema import STRUCTURED_MEMORY_KEYS
        entry.search_text = build_search_text(content=entry.content, tags=entry.tags,
                                             fields={k: getattr(entry, k) for k in STRUCTURED_MEMORY_KEYS})
        entry.l1_overview = build_l1_overview(constraints=entry.constraints, decision=entry.decision,
                                             toolchain=entry.toolchain, tags=entry.tags, source=entry.source)
    if change["keep_expiry"]:
        entry.expires_at = previous.expires_at
    entries.remove(previous)
    return previous


def _file(base, key):
    desktop_scope.require(re.fullmatch("[a-f0-9]{64}", key or ""), "invalid_memory_revision")
    return desktop_scope.checked(base / (key + ".json"))


class _Deleted(desktop_scope.Unavailable):
    """A verified revocation, distinct from a damaged or foreign revision."""


def _local_row(base, ref, owner):
    path = _file(base, ref)
    row = read_json(path)
    desktop_scope.require(digest(row) == ref and row["owner"] == owner, "memory_scope_changed")
    if (base / ("deleted-" + digest([row["scope"], row["id"]]))).exists():
        raise _Deleted("memory_deleted")
    if _expired(row["body"].get("expires_at")):
        raise _Deleted("memory_expired")
    if row.get("archive"):
        original = base.parent.parent / row["scope"]
        archive = desktop_scope.checked(Path(str(original) + ".archive") / (row["archive"] + ".json"))
        content = read_json(archive)
        actual = hashlib.sha256(json.dumps(content, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        desktop_scope.require(actual == row["archive"] and content["id"] == row["id"])
    return row


def _revoked(base, link):
    return (base / ("deleted-" + digest([link["scope"], link["id"]]))).exists()


def _head(base, scope, memory_id):
    return desktop_scope.checked(base / ("revised-" + digest([scope, memory_id])))


def remember_detached(path, entries, parsed):
    """Keep a version marker when an edited source leaves its active store."""
    if not desktop_scope.managed():
        return
    active = {entry.id for entry in entries}
    for entry in parsed:
        if entry.previous_revision and entry.id not in active:
            path = Path(path)
            root = path.parents[1 if path.name == "memory.json" else 2]
            scope = path.relative_to(root).as_posix()
            base = _history(root)
            if not (base / ("deleted-" + digest([scope, entry.id]))).exists():
                write_json(_head(base, scope, entry.id), {
                    "scope": scope, "id": entry.id, "owner": desktop_scope.scope(root),
                    "previous_revision": entry.previous_revision,
                })


def _check_source(base, row, cache):
    # Archive previews share the logical version of the full body. Avoid
    # invalidating a link merely because its source was excerpted or moved.
    scope, mid = row["scope"], row["id"]
    version = row["body"].get("previous_revision", "")
    # The active JSON file is the commit point. Preparing a revision alone
    # must never invalidate a copy if publication fails.
    key = ("active", scope)
    if key not in cache:
        path = desktop_scope.checked(base.parent.parent / scope)
        rows = json.loads(path.read_bytes()) if path.exists() else []
        desktop_scope.require(isinstance(rows, list))
        cache[key] = {item["id"]: item for item in rows}
    current = cache[key].get(mid)
    if current is None:
        head = _head(base, scope, mid)
        if head.exists():
            detached = read_json(head)
            desktop_scope.require(detached["owner"] == row["owner"] and detached["scope"] == scope
                                  and detached["id"] == mid)
            if detached["previous_revision"] != version:
                raise _Deleted("memory_superseded")
    elif current.get("previous_revision", "") != version:
        active = _local_row(base, current["revision_ref"], row["owner"])
        desktop_scope.require(active["id"] == mid and active["scope"] == scope
                              and active["body"] == _payload(current))
        raise _Deleted("memory_superseded")


def _read(base, ref, owner, cache, metadata=None):
    """Verify ancestry in postorder, without a recursion limit on old merge chains."""
    pending = [(ref, None)]
    while pending:
        current, row = pending.pop()
        if current in cache:
            continue
        if row is None:
            row = _local_row(base, current, owner)
            independent = row.get("independent") is True and row["kind"] in {"promote", "copy", "move"}
            if row["parents"] and not independent:
                pending.append((current, row))
                for link in row["parents"]:
                    if _revoked(base, link):
                        raise _Deleted("memory_deleted")
                    pending.append((link["revision"], None))
                continue
            parents = ()
        else:
            parents = row["parents"]
        linked, size, keys = False, 1, set()
        for parent in parents:
            source = parent["revision"]
            original = cache[source]
            desktop_scope.require(original["id"] == parent["id"] and original["scope"] == parent["scope"])
            if original["scope"] != row["scope"]:
                _check_source(base, original, cache)
            if metadata is not None:
                inherited, count, digests = metadata[source]
                linked |= original["scope"] != row["scope"] or inherited
                size += count
                if row["kind"] in {"archive", "merge"}:
                    keys.update(digests)
        if metadata is not None:
            keys.update(_legacy_keys(row["body"].get("tags", [])))
            metadata[current] = linked, size, keys
        cache[current] = row
    return cache[ref]


def _legacy_keys(tags):
    return {tag.split(":")[-1] for tag in tags
            if isinstance(tag, str) and re.fullmatch(r"tcode:idempotency:[0-9a-f]{64}", tag)}


def idempotency_keys(entry):
    # Old previews truncated the tag or dropped it. Use only the verified
    # original, never a prefix of a user-supplied digest.
    return list(dict.fromkeys([*entry.idempotency_digests,
                               *sorted(getattr(entry, "_legacy_keys", _legacy_keys(entry.tags)))]))


def _annotate(entry, metadata):
    entry._linked, entry._history_size, entry._legacy_keys = metadata[entry.revision_ref]
    return entry


def trace(workdir, revision):
    """Internal, owner-checked lookup. No memory bodies go to logs or audit."""
    owner = desktop_scope.scope(workdir)
    return _read(_history(workdir), revision, owner, {})


def source_body(workdir, entry, path):
    """Promote original fields, never the rendered L2 label or archive excerpt."""
    if desktop_scope.managed():
        row = trace(workdir, entry.revision_ref)
        while row["kind"] == "archive":
            row = trace(workdir, row["parents"][0]["revision"])
        return row["body"]
    body = _payload(entry)
    # Standalone stores have no revision graph. Check the content-addressed
    # archive against both the stored checksum and ID before using its body.
    while match := re.search(r"\n\[archived:([0-9a-f]{64})\]$", body["content"]):
        checksum = match.group(1)
        archive = desktop_scope.checked(Path(str(path) + ".archive") / (checksum + ".json"))
        record = read_json(archive)
        actual = hashlib.sha256(json.dumps(record, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        desktop_scope.require(actual == checksum and record["id"] == entry.id, "memory_archive_unavailable")
        body = record
    return body


def _record(workdir, key, entry, kind, parents=(), *, operation=None, archive="", independent=False):
    owner = desktop_scope.scope(workdir)
    base = _history(workdir)
    base.mkdir(exist_ok=True, mode=0o700)
    links = []
    for parent in parents:
        original = _read(base, parent, owner, {})
        if original["scope"] != key:
            _check_source(base, original, {})
        links.append(dict(id=original["id"], scope=original["scope"], revision=parent))
    if kind in {"merge", "archive"}:
        desktop_scope.require(links and all(link["scope"] == key for link in links))
    row = dict(id=entry.id, owner=owner, scope=key, kind=kind, body=_payload(entry),
               operation=operation or uuid4().hex, parents=links, archive=archive)
    if independent:
        row["independent"] = True
    ref = digest(row)
    write_json(_file(base, ref), row)
    entry.revision_ref = ref
    return entry


def bind(entry, path, workdir, *, transfer=None, previous=None):
    if desktop_scope.managed():
        key = Path(path).relative_to(workdir).as_posix()
        if previous is not None:
            # A correction supersedes the body. Only lifetime dependencies stay
            # strong, so repeated edits do not pin all old content in history.
            parents = ()
            if is_linked(previous):
                original = trace(workdir, previous.revision_ref)
                while original["kind"] == "archive":
                    original = trace(workdir, original["parents"][0]["revision"])
                parents = tuple(link["revision"] for link in original["parents"])
            _record(workdir, key, entry, "update", parents)
            entry._linked = bool(parents)
        elif transfer:
            desktop_scope.require(key == transfer["to"])
            entry.id = transfer["target"]
            _record(workdir, key, entry, transfer["kind"], (transfer["revision"],),
                    operation=transfer["operation"], independent=transfer.get("independent", False))
            entry._linked = not transfer.get("independent", False)
        else:
            _record(workdir, key, entry, "original")
    return entry


def merge(output, left, right, workdir):
    if desktop_scope.managed():
        desktop_scope.require(not is_linked(left) and not is_linked(right), "memory_lifetime_mismatch")
        source = trace(workdir, left.revision_ref)
        _record(workdir, source["scope"], output, "merge", (left.revision_ref, right.revision_ref))
        output._history_size = 1 + getattr(left, "_history_size", 1) + getattr(right, "_history_size", 1)
    return output


def can_merge(entry):
    # Keep repeated compaction from building unbounded, permanently live trees.
    from .conventions import convention
    return (not is_linked(entry) and not entry.expires_at and not entry.previous_revision
            and not convention(entry.content)
            and getattr(entry, "_history_size", 1) < 64
            and len(idempotency_keys(entry)) < 16)


def is_linked(entry):
    """A cross-scope dependency can be revoked separately from its neighbors."""
    return getattr(entry, "_linked", False)


def archive(source, preview, path, digest_value, kind):
    if desktop_scope.managed():
        workdir = Path(path).parents[1 if kind == "global" else 2]
        key = Path(path).relative_to(workdir).as_posix()
        _record(workdir, key, preview, "archive", (source.revision_ref,), archive=digest_value)
        preview._linked = is_linked(source)
        preview._history_size = 1 + getattr(source, "_history_size", 1)
    return preview


def _survivors(entry, key, base, owner, cache, metadata):
    """Unwind only legacy same-scope merges with a positively revoked source."""
    survivors, pending = [], [entry]
    while pending:
        item = pending.pop()
        ref = item.revision_ref
        try:
            row = _local_row(base, ref, owner)
        except _Deleted:
            continue
        desktop_scope.require(row["scope"] == key and row["body"] == _payload(item))
        try:
            _read(base, ref, owner, cache, metadata)
        except _Deleted:
            if row["kind"] not in {"merge", "archive"}:
                continue
            for link in reversed(row["parents"]):
                desktop_scope.require(link["scope"] == key)
                if _revoked(base, link):
                    continue
                revision = link["revision"]
                parent = _local_row(base, revision, owner)
                desktop_scope.require(parent["id"] == link["id"] and parent["scope"] == key)
                pending.append(type(entry)(**parent["body"], revision_ref=revision))
        else:
            survivors.append(_annotate(item, metadata))
    return survivors


def partition(entries, path, workdir, *, strict=False):
    """Return valid entries and quarantined records. Never guess when integrity checks fail."""
    if not desktop_scope.managed():
        active = [entry for entry in entries if not _expired(entry.expires_at)]
        if strict and len(active) != len(entries):
            raise _Deleted("memory_expired")
        return active, []
    owner = desktop_scope.scope(workdir)
    key = Path(path).relative_to(workdir).as_posix()
    base, cache, result, metadata = _history(workdir), {}, [], {}
    isolated = []
    for entry in entries:
        try:
            try:
                row = _read(base, entry.revision_ref, owner, cache, metadata)
            except _Deleted:
                if strict:
                    raise
                result.extend(_survivors(entry, key, base, owner, cache, metadata))
                continue
            desktop_scope.require(row["scope"] == key and row["body"] == _payload(entry))
            _annotate(entry, metadata)
        except (Blocked, OSError, KeyError, TypeError, ValueError, RecursionError) as exc:
            if strict:
                raise desktop_scope.Unavailable("memory_source_unavailable") from exc
            isolated.append(entry)
            continue
        result.append(entry)
    return result, isolated


def visible(entries, path, workdir, *, strict=False):
    return partition(entries, path, workdir, strict=strict)[0]


def check_move(workdir, path, matched):
    active = _transfer.get()
    if active and active["from"] == Path(path).relative_to(workdir).as_posix():
        desktop_scope.require(len(matched) == 1 and matched[0].id == active["source"]
                              and revision(matched[0]) == active["revision"], "memory_revision_changed")
        visible(matched, path, workdir, strict=True)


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
    _head(base, key, memory_id).unlink(missing_ok=True)


def cleanup(workdir, path):
    if not desktop_scope.managed():
        return
    owner = desktop_scope.scope(workdir)
    key = Path(path).relative_to(workdir).as_posix()
    base = _history(workdir)
    doomed = {}
    for item in base.glob("*.json"):
        if re.fullmatch("[a-f0-9]{64}", item.stem):
            row = read_json(item)
            desktop_scope.require(digest(row) == item.stem and row["owner"] == owner)
            if row["scope"] == key:
                doomed.setdefault(row["id"], []).append(item)
    # Publish every revocation before removing any body. A dependent copy
    # checks its parent's tombstone before trying to open the old revision.
    for memory_id in doomed:
        revoke(workdir, path, memory_id)
    for items in doomed.values():
        for item in items:
            item.unlink(missing_ok=True)


@contextmanager
def _moving(receipt):
    token = _transfer.set(receipt)
    try:
        yield
    finally:
        _transfer.reset(token)


def promote(service, origin, target, source_id, operation, move, put, *, independent=False):
    """Resume after publication by looking up the original target, never by text."""
    workdir = service.workdir
    owner = desktop_scope.scope(workdir)
    base = _history(workdir)
    base.mkdir(exist_ok=True, mode=0o700)
    def key(loc):
        return service._scope_path(*loc).relative_to(workdir).as_posix()

    intent = {"from": key(origin), "to": key(target), "source": source_id, "owner": owner,
              "operation": operation, "kind": "move" if move else "promote" if target[0] == "global" else "copy"}
    intent["independent"] = independent
    desktop_scope.require(origin != target and 0 < len(operation) <= 128)
    action = desktop_scope.checked(base / ("op-" + digest(operation) + ".json"))
    with file_transaction(action):
        if action.is_file():
            receipt = read_json(action)
            receipt.setdefault("independent", False)
            desktop_scope.require(all(receipt[k] == v for k, v in intent.items()), "memory_operation_conflict")
            if receipt.get("done"):
                desktop_scope.require(service._get_raw(*target, receipt["target"]), "memory_target_unavailable")
                return receipt["target"]
            original = service._get_raw(*origin, source_id)
        else:
            original = service._get_raw(*origin, source_id)
            if original is None:
                raise KeyError("memory not found")
            receipt = {**intent, "target": str(uuid4()), "revision": original.revision_ref}
            write_json(action, receipt)
        if original:
            desktop_scope.require(original.revision_ref == receipt["revision"], "memory_revision_changed")
        prior = service._get_raw(*target, receipt["target"])
        if prior is None:
            desktop_scope.require(original is not None and not receipt.get("published"))
            put(original, receipt)
            prior = service._get_raw(*target, receipt["target"])
        desktop_scope.require(prior, "memory_target_unavailable")
        row = trace(workdir, prior.revision_ref)
        while row["kind"] == "archive":
            row = trace(workdir, row["parents"][0]["revision"])
        desktop_scope.require(row["operation"] == operation and row["id"] == receipt["target"],
                              "memory_target_unavailable")
        write_json(action, {**receipt, "published": True})
        if move and original:
            with _moving(receipt):
                desktop_scope.require(service._delete_raw(*origin, source_id))
        write_json(action, {**receipt, "done": True})
        return receipt["target"]
