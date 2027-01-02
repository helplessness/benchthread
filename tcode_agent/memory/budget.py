"""Bound active JSON memory while retaining original records on disk."""

import hashlib
import json
import os
from dataclasses import replace
from pathlib import Path

from .. import desktop_scope
from ..atomic_storage import atomic_write_json
from .indexing import persistent_memory_record, records_contain_embeddings
from . import lineage, usage
from .recall import vector_text
from .retention import publication_guard
from .retriever import _hashed_embedding, cosine_similarity


def archive_record(entry, base_path):
    record = persistent_memory_record(entry)
    digest = hashlib.sha256(json.dumps(record, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    directory = Path(str(base_path) + ".archive")
    if desktop_scope.managed():
        desktop_scope.checked(directory)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{digest}.json"
    if desktop_scope.managed():
        desktop_scope.checked(target)
    if target.exists():
        if json.loads(target.read_text(encoding="utf-8")) != record:
            raise ValueError("Damaged memory archive")
    else:
        atomic_write_json(target, record)
    return digest


def compact_once(entries, base_path, workdir, merge):
    """Keep the last insertion addressable. Never tie independent records to revocable copies."""
    eligible = []
    for i, item in enumerate(entries[:-1]):
        if lineage.can_merge(item):
            eligible.append(i)
            if len(eligible) == 64:
                break
    result = list(entries)
    if len(eligible) < 2:
        # Archive an older dependent copy or saturated tree on its own.
        index = next(i for i, item in enumerate(entries[:-1]) if not lineage.can_merge(item))
        archive_record(result.pop(index), base_path)
        return result
    # Do not block the writer lock on a remote embedding provider.
    vectors = [_hashed_embedding(vector_text(entries[i].search_text or entries[i].content)) for i in eligible]
    pairs = ((i, j) for i in range(len(eligible)) for j in range(i + 1, len(eligible)))
    a, b = max(pairs, key=lambda pair: cosine_similarity(vectors[pair[0]], vectors[pair[1]]))
    left, right = eligible[a], eligible[b]
    result[left] = merge(entries[left], entries[right], workdir=workdir)
    result.pop(right)
    return result


def publish_records(path, entries, parsed, raw, isolated):
    invalid = {id(entry) for entry in isolated}
    records = [persistent_memory_record(item) for item in entries]
    records.extend(row for item, row in zip(parsed, raw) if id(item) in invalid)
    lineage.remember_detached(path, [*entries, *isolated], parsed)
    atomic_write_json(path, records)
    usage.prune(path, entries)


def delete_record(manager, path, workdir, memory_id):
    """Called with the data file locked. Never discard malformed neighbors."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    parsed = manager._deserialize(raw)
    if not isinstance(raw, list) or len(parsed) != len(raw):
        raise ValueError("Invalid memory record, refusing to delete")
    matched = [entry for entry in parsed if entry.id == memory_id]
    if not matched:
        return None
    lineage.check_move(workdir, path, matched)
    lineage.revoke(workdir, path, memory_id)
    remaining = [e for e in parsed if e.id != memory_id]
    active, isolated = lineage.partition(remaining, path, workdir)
    publish_records(path, active, parsed, raw, isolated)
    return active


def load_bounded(manager, path, workdir, scope, compact):
    """Called under the data lock. Keep quarantined rows byte-for-byte when possible."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    parsed = manager._deserialize(raw)
    if not isinstance(raw, list) or len(parsed) != len(raw):
        raise ValueError("Invalid memory record, refusing to overwrite existing data")
    active, isolated = lineage.partition(parsed, path, workdir)
    bounded = enforce_memory_budget(compact(active), path, scope)
    quarantined = {id(item) for item in isolated}
    if (len(bounded) != len(parsed) - len(isolated)
            or any(a is not b for a, b in zip(bounded, (e for e in parsed if id(e) not in quarantined)))
            or records_contain_embeddings(raw)):
        with publication_guard(workdir):
            lineage.visible(bounded, path, workdir, strict=True)
            publish_records(path, bounded, parsed, raw, isolated)
    return bounded


def enforce_memory_budget(entries, base_path, scope="global"):
    name = "TCODE_MEMORY_MAX_BYTES" if scope == "global" else f"TCODE_{scope.upper()}_MEMORY_MAX_BYTES"
    defaults = {"global": 4_194_304, "team": 2_097_152, "worker": 4_194_304, "session": 524_288}
    try:
        limit = max(4096, int(os.environ.get(name, defaults[scope])))
    except (ValueError, TypeError):
        limit = defaults[scope]
    result = list(entries)

    # Same UTF-8 layout as atomic_write_json(indent=2), with linear accounting
    # instead of serializing the entire collection after each excerpt.
    def record_size(item):
        return len(json.dumps([persistent_memory_record(item)], ensure_ascii=False, indent=2).encode()) - 2

    sizes = [record_size(item) for item in result]
    total = 2 + sum(sizes)
    if total <= limit:
        return result
    ordered = sorted(range(len(result)), key=lambda i: (not lineage.is_linked(result[i]), result[i].created_at))
    for index in ordered:
        if total <= limit:
            break
        original = result[index]
        if original.content.endswith("]") and "\n[archived:" in original.content and sizes[index] <= limit - 2:
            continue
        changes = {}
        for key, value in persistent_memory_record(original).items():
            if key in {"id", "created_at", "updated_at", "idempotency_digests"}:
                continue
            if isinstance(value, str):
                changes[key] = value[:160]
            elif isinstance(value, list):
                changes[key] = [str(item)[:80] for item in value[:8]]
        changes.update(idempotency_digests=lineage.idempotency_keys(original), embedding=[])

        def excerpt(checksum):
            text = original.content[:320] + f"\n[archived:{checksum}]"
            return replace(original, **{**changes, "content": text, "search_text": text, "l2_detail": text})

        # A short record can grow when a marker is appended. Skip it then.
        estimate = record_size(excerpt("0" * 64))
        if estimate >= sizes[index] and sizes[index] <= limit - 2:
            continue
        if estimate > limit - 2:
            # A multibyte payload and long structured fields can overflow the
            # minimum budget even after shortening each field separately.
            changes.update(tags=[], constraints=[], toolchain=[], task_type="", goal="", decision="",
                           failure_reason="", outcome="", l0_summary="", l1_overview="", source=original.source[:40])
        digest = archive_record(original, base_path)
        candidate = excerpt(digest)
        if record_size(candidate) > limit - 2:
            text = original.content[:60] + f"\n[archived:{digest}]"
            candidate = replace(candidate, content=text, search_text=text, l2_detail=text)
        result[index] = lineage.archive(original, candidate, base_path, digest, scope)
        new_size = record_size(result[index])
        total += new_size - sizes[index]
        sizes[index] = new_size
    removed = set()
    for index in ordered:
        if total <= limit:
            break
        if index == len(result) - 1:
            continue
        archive_record(result[index], base_path)
        removed.add(index)
        total -= sizes[index]
    if total > limit:
        raise ValueError("Memory metadata exceeds the active byte budget")
    return [item for i, item in enumerate(result) if i not in removed]
