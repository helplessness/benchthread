"""Per-revision recall statistics, outside the canonical memory and vector index."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from pathlib import Path

from .. import desktop_scope
from ..atomic_storage import atomic_write_json, file_transaction
from . import lineage
from .lineage import revision

log = logging.getLogger(__name__)
_COUNTERS = ("hit_count", "helpful_count", "unhelpful_count")


def usage_path(base):
    path = Path(str(base) + ".usage.json")
    return desktop_scope.checked(path) if desktop_scope.managed() else path


def _read(path):
    try:
        if path.is_symlink():
            return {}
        rows = json.loads(path.read_bytes())
        return rows if isinstance(rows, dict) else {}
    except FileNotFoundError:
        return {}
    except (ValueError, RecursionError):
        log.warning("Ignoring damaged memory usage statistics")
        return {}


def _stats(entry, rows):
    row = rows.get(entry.id)
    if not isinstance(row, dict) or row.get("revision") != (getattr(entry, "revision", None) or revision(entry)):
        row = {}
    stats = {key: row[key] if type(row.get(key)) is int and 0 <= row[key] <= 2**63 else 0
             for key in _COUNTERS}
    stamp = row.get("last_hit_at")
    stats["last_hit_at"] = stamp if isinstance(stamp, str) and len(stamp) <= 40 else ""
    return stats


def attach(entries, base):
    try:
        rows = _read(usage_path(base))
    except (OSError, desktop_scope.Unavailable):
        rows = {}
    for item in entries:
        item.revision = revision(item)
        item.score = None
        vars(item).update(_stats(item, rows))


def public_fields(item):
    return {
        "revision": getattr(item, "revision", None) or revision(item),
        "score": getattr(item, "score", None),
        "last_hit_at": getattr(item, "last_hit_at", ""),
        **{key: getattr(item, key, 0) for key in _COUNTERS},
    }


def prune(base, entries):
    """Run under the store lock after publication. A cache failure cannot undo a write."""
    try:
        path = usage_path(base)
        rows = _read(path)
        if not rows:
            return
        keep = {item.id: rows[item.id] for item in entries if isinstance(rows.get(item.id), dict)
                and rows[item.id].get("revision") == revision(item)}
        if not keep:
            path.unlink(missing_ok=True)
        elif len(keep) != len(rows):
            atomic_write_json(path, keep)
    except (OSError, desktop_scope.Unavailable):
        log.warning("Could not prune memory usage statistics")


def _record(manager, base, workdir, expected, helpful=None):
    """Recheck selected IDs under the publisher's lock. Never resurrect a deleted store."""
    if not base.is_file():
        return {}
    with file_transaction(base):
        if not base.is_file():
            return {}
        records = json.loads(base.read_bytes())
        if not isinstance(records, list):
            raise ValueError("Invalid memory store")
        selected = [r for r in records if isinstance(r, dict) and r.get("id") in expected]
        active = lineage.visible(manager._deserialize(selected), base, workdir)
        valid = {e.id: e for e in active if expected.get(e.id) == revision(e)}
        if not valid:
            return {}
        try:
            return _write_stats(base, valid, expected, helpful)
        except (OSError, desktop_scope.Unavailable) as exc:
            if helpful is not None:
                raise ValueError("memory_feedback_unavailable") from exc
            # The read was verified. Keep the previous counters when the
            # optional statistics cache cannot be written.
            log.warning("Could not record memory hits")
            return {key: {} for key in valid}


def _write_stats(base, valid, expected, helpful):
    path = usage_path(base)
    rows = _read(path)
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    updated = {}
    for item in valid.values():
        stats = _stats(item, rows)
        if helpful is None:
            stats["hit_count"] += 1
            stats["last_hit_at"] = now
        else:
            stats["helpful_count" if helpful else "unhelpful_count"] += 1
        updated[item.id] = {"revision": expected[item.id], **stats}
    rows.update(updated)
    atomic_write_json(path, rows)
    return updated


def record_hits(manager, base, workdir, entries):
    if not entries:
        return []
    verified = _record(manager, base, workdir, {e.id: e.revision for e in entries})
    results = []
    for item in entries:
        if item.id in verified:
            vars(item).update(verified[item.id])
            results.append(item)
    return results


def feedback(manager, base, workdir, memory_id, expected_revision, helpful):
    updated = _record(manager, base, workdir, {memory_id: expected_revision}, helpful)
    if len(updated) != 1:
        raise ValueError("memory_revision_changed")
    return updated[memory_id]
