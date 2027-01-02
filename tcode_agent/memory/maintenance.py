"""Operator maintenance over validated project memory under the store's data lock."""
from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path

from ..atomic_storage import atomic_write_json
from . import lineage
from .indexing import persistent_memory_record
from .manager import MemoryManager


def _age_days(entry, now):
    try:
        updated = datetime.fromisoformat(entry.updated_at)
        return (now - (updated if updated.tzinfo else updated.replace(tzinfo=timezone.utc))).days
    except ValueError:
        return 0


def _stats(entries, path):
    sources, tags, ages = Counter(), Counter(), Counter()
    now = datetime.now(timezone.utc)
    for item in entries:
        sources[item.source.split(",")[0].strip()] += 1
        tags.update(item.tags)
        days = _age_days(item, now)
        ages["last_week" if days <= 7 else "last_month" if days <= 30 else
             "last_quarter" if days <= 90 else "older"] += 1
    return entries, {
        "count": len(entries), "file_size_bytes": path.stat().st_size if path.exists() else 0,
        "sources": dict(sources), "top_tags": dict(tags.most_common(10)),
        "age_distribution": {key: ages[key] for key in ("last_week", "last_month", "last_quarter", "older")},
    }


def _deduplicate(entries, workdir, threshold):
    threshold = max(0.5, min(threshold, 0.99))
    tokens = [set(f"{item.content} {item.goal} {item.task_type}".lower().split())
              if lineage.can_merge(item) else set() for item in entries]
    skipped, result = set(), []
    for i, entry in enumerate(entries):
        if i in skipped:
            continue
        best, score = None, 0.0
        if tokens[i]:
            for j in range(i + 1, len(entries)):
                if j in skipped or not tokens[j]:
                    continue
                overlap = len(tokens[i] & tokens[j])
                similarity = overlap / (len(tokens[i]) + len(tokens[j]) - overlap)
                if similarity > score:
                    best, score = j, similarity
                    if score == 1.0:
                        break
        if best is not None and score >= threshold:
            entry = MemoryManager._merge_pair(entry, entries[best], workdir=workdir)
            skipped.add(best)
        result.append(entry)
    return result, dict(merged=len(skipped), before=len(entries), after=len(result), threshold=threshold)


def _archive(entries, path, days):
    days = max(7, min(days, 365))
    now = datetime.now(timezone.utc)
    keep, archive = [], []
    for entry in entries:
        if not entry.tags and not entry.idempotency_digests and _age_days(entry, now) > days:
            archive.append(persistent_memory_record(entry))
        else:
            keep.append(entry)
    report = dict(archived=len(archive), before=len(entries), after=len(keep), archive_days=days)
    if archive:
        existing = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
        if not isinstance(existing, list) or len(MemoryManager._deserialize(existing)) != len(existing):
            raise ValueError("Invalid memory archive, refusing to overwrite")
        # If interrupted after publishing the archive, a retry must not append duplicates.
        known = {(item["id"], item.get("revision_ref")) for item in existing}
        existing.extend(item for item in archive if (item["id"], item.get("revision_ref")) not in known)
        atomic_write_json(path, existing)
        report.update(archive_total=len(existing), archive_path=str(path))
    return keep, report


def maintain_global(workdir, action, *, threshold, archive_days):
    path = Path(MemoryManager._memory_path(workdir))

    def transform(entries):
        if action == "stats":
            return _stats(entries, path)
        if action == "deduplicate":
            return _deduplicate(entries, workdir, threshold)
        if action == "archive":
            return _archive(entries, path.with_name("memory_archive.json"), archive_days)
        raise ValueError("Unsupported maintenance action")

    return MemoryManager.maintain(workdir, transform)
