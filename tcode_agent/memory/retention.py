"""Reclaim unreachable revisions and automatic archives in managed projects."""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
import heapq
import hashlib
import json
import logging
import os
import re
import time
from pathlib import Path

from .. import desktop_scope
from ..atomic_storage import file_transaction
from ..maintenance.paths import Blocked, digest, read_json
from .indexing import persistent_memory_record, store_version

log = logging.getLogger(__name__)
_DAY = 86400
_HEX = re.compile("[a-f0-9]{64}")


def _limit(value, default):
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


def _stores(base):
    yield base / "memory.json"
    for kind in ("sessions", "teams", "workers"):
        folder = desktop_scope.checked(base / kind)
        for path in folder.glob("*_memory.json*"):
            if path.name.endswith("_memory.json") or path.name.endswith("_memory.json.archive"):
                yield path.with_name(path.name.removesuffix(".archive"))


@contextmanager
def publication_guard(workdir):
    """Serialize reuse of detached revisions and archives with reclamation."""
    if desktop_scope.managed():
        history = desktop_scope.checked(Path(workdir) / ".tcode/memory.history")
        history.mkdir(exist_ok=True, mode=0o700)
        marker = desktop_scope.checked(history / ".last-collection")
        desktop_scope.checked(history / ".last-collection.lock")
        with file_transaction(marker):
            yield
    else:
        yield


def _sweep(workdir, now, days, budget):
    owner = desktop_scope.scope(workdir)
    base = desktop_scope.checked(Path(workdir) / ".tcode")
    history = desktop_scope.checked(base / "memory.history")
    files, links, revisions, live = {}, {}, {}, set()
    # Only files in verified project stores may become deletion candidates.
    # A retained archive also owns its source revision, even when not active.
    detached = {}
    for marker in history.glob("revised-*"):
        if not _HEX.fullmatch(marker.name.removeprefix("revised-")):
            continue
        files[marker] = store_version(desktop_scope.checked(marker))
        data = read_json(marker)
        key = data["scope"], data["id"]
        desktop_scope.require(data["owner"] == owner and marker.name == "revised-" + digest(key)
                              and _HEX.fullmatch(data["previous_revision"]))
        detached[key] = marker
        links[marker] = []
    for path in history.glob("*.json"):
        if not _HEX.fullmatch(path.stem):
            continue  # never remove receipts or tombstones
        files[path] = store_version(desktop_scope.checked(path))
        row = read_json(path)
        desktop_scope.require(digest(row) == path.stem and row["owner"] == owner)
        revisions[path.stem] = row["scope"], row["id"], digest(row["body"])
        links[path] = []
        # The last retained revision can still be referenced by a linked
        # target. Reclaim its supersession marker only after all such bodies.
        marker = detached.get((row["scope"], row["id"]))
        if marker:
            links[path].append(marker)
        for parent in row["parents"]:
            ref = parent["revision"]
            desktop_scope.require(_HEX.fullmatch(ref))
            target = history / (ref + ".json")
            if (history / ("deleted-" + digest([parent["scope"], parent["id"]]))).exists():
                continue  # scope cleanup intentionally removed the original
            links[path].append(target)
        if row.get("archive"):
            desktop_scope.require(_HEX.fullmatch(row["archive"]))
            links[path].append(Path(workdir) / (row["scope"] + ".archive") / (row["archive"] + ".json"))

    def verified_ref(row, store):
        payload = persistent_memory_record(row)
        ref = payload.pop("revision_ref")
        desktop_scope.require(revisions[ref] == (store.relative_to(workdir).as_posix(), row["id"], digest(payload)))
        return history / (ref + ".json")

    stores = set(_stores(base))
    for path in stores | {base / "memory_archive.json"}:
        store = base / "memory.json" if path.name == "memory_archive.json" else path
        if desktop_scope.checked(path).exists():
            rows = json.loads(path.read_bytes())
            desktop_scope.require(isinstance(rows, list))
            live.update(verified_ref(row, store) for row in rows)
        if path not in stores:
            continue
        directory = desktop_scope.checked(Path(str(path) + ".archive"))
        for archive in directory.glob("*.json"):
            if not _HEX.fullmatch(archive.stem):
                continue
            files[archive] = store_version(desktop_scope.checked(archive))
            record = read_json(archive)
            checksum = hashlib.sha256(json.dumps(record, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
            desktop_scope.require(checksum == archive.stem)
            links[archive] = [verified_ref(record, store)]

    # Reclaim leaves first. A surviving child pins every ancestor, even if
    # an older parent alone would be eligible under the byte or age policy.
    references = Counter(target for children in links.values() for target in children)
    desktop_scope.require(references.keys() <= files.keys())
    total = sum(info[2] for info in files.values())
    candidates = [(v[3], path) for path, v in files.items() if not references[path] and path not in live]
    heapq.heapify(candidates)
    reclaimed = 0
    while candidates:
        mtime_ns, path = heapq.heappop(candidates)
        age = now - mtime_ns / 1e9
        if age < _DAY or not ((days and age >= days * _DAY) or (budget and total > budget)):
            break
        if store_version(desktop_scope.checked(path)) != files[path]:
            continue
        path.unlink()
        reclaimed += files[path][2]
        total -= files[path][2]
        for target in links[path]:
            references[target] -= 1
            if not references[target] and target not in live:
                heapq.heappush(candidates, (files[target][3], target))
    return reclaimed


def collect(workdir, *, force=False):
    """Run opportunistically after publication, at most once per project per day."""
    if not desktop_scope.managed():
        return 0
    days = _limit(os.environ.get("TCODE_MEMORY_HISTORY_DAYS"), 90)
    budget = _limit(os.environ.get("TCODE_MEMORY_HISTORY_MAX_BYTES"), 268435456)
    if not days and not budget:
        return 0
    try:
        marker = desktop_scope.checked(Path(workdir) / ".tcode/memory.history/.last-collection")
        now = time.time()
        if not force and marker.exists() and marker.stat().st_mtime > now - _DAY:
            return 0
        with publication_guard(workdir):
            if not force and marker.exists() and marker.stat().st_mtime > now - _DAY:
                return 0
            # Limit repeated attempts against a damaged snapshot as well.
            marker.touch()
            return _sweep(workdir, now, days, budget)
    except (Blocked, OSError, KeyError, TypeError, ValueError, AttributeError, RecursionError):
        log.warning("Skipped memory history cleanup because the snapshot could not be verified")
        return 0
