"""Read-only migration of v1 workspace comparisons using the installed owner's mapping."""
from __future__ import annotations

from pathlib import Path

from ..plugins.packaged import LEGACY_WORKFLOWS, installed, run_directory, run_document
from .comparison_data import payload

LEGACY = LEGACY_WORKFLOWS["comparison"]


def _profile():
    spec = installed().get(LEGACY["owner"], {}).get("legacy_comparison")
    if not spec:
        raise OSError("Legacy comparison provider unavailable")
    return spec


def runs(workdir):
    root = Path(workdir)
    directory = run_directory(root, LEGACY["owner"])
    current = directory
    while current != root:
        if current.is_symlink():
            raise ValueError("unsafe_artifact_path")
        current = current.parent
    if root.is_symlink():
        raise ValueError("unsafe_artifact_path")
    if directory.is_dir() and LEGACY["owner"] in installed():
        for item in sorted(directory.iterdir())[:200]:
            if not item.is_symlink() and item.is_dir():
                yield item.name


def _read(workdir, run_id, filename):
    doc, digest = run_document(workdir, LEGACY["owner"], run_id, filename)
    if doc.get("run_id", run_id) != run_id:
        raise ValueError("invalid_record_identity")
    return doc, digest


def _row(item, spec):
    if not isinstance(item, dict):
        raise ValueError("invalid_item")
    key = item.get(spec["identity"])
    details = []
    for field, label in spec["text"].items():
        if field in item:
            details.append({"label": label, "text": item[field]})
    for field, label in spec["notes"].items():
        notes = item.get(field, [])
        if not isinstance(notes, list):
            raise ValueError("invalid_notes")
        details.extend({"label": label, "text": note} for note in notes)
    for field, label in spec["groups"].items():
        statements = item.get(field, [])
        if not isinstance(statements, list):
            raise ValueError("invalid_statements")
        for s in statements:
            if not isinstance(s, dict) or not isinstance(s.get("kind", ""), str):
                raise ValueError("invalid_statement")
            details.append({"label": label + (" · " + s["kind"] if s.get("kind") else ""),
                            "text": s.get("statement", ""), "source_refs": s.get("source_refs", [])})
    return {"candidate_id": key, "label": item.get(spec["label"]) or key,
            "fields": {c["key"]: item.get(c["key"]) for c in spec["columns"]},
            "details": details, "sources": item.get("sources", [])}


def project(workdir, run_id, *, item_id=None):
    spec = _profile()
    doc, digest = _read(workdir, run_id, spec["record"])
    items = doc.get(spec["items"])
    if doc.get("run_id") != run_id or not isinstance(items, list) or not 1 <= len(items) <= 200:
        raise ValueError("invalid_legacy_comparison")
    result = payload({"schema": "tcode.comparison-data.v1", "result_id": run_id,
                      **{k: spec[k] for k in ("title", "note", "item_type", "actions", "columns")},
                      "candidates": [_row(item, spec) for item in items]}, limit=4_000_000)
    if item_id is not None:
        item = next((i for i in items if i[spec["identity"]] == item_id), None)
        if not item:
            raise ValueError("candidate_not_found")
        return item, digest
    return {**result, "run_id": run_id, "result_digest": digest}


def archived_reference(workdir, run_id, reference):
    """No imports or live library fallback. Only exact, version-bound archived evidence."""
    spec = _profile()["evidence"]
    if not reference.startswith(spec["reference_prefix"]):
        return {"status": "unverified", "reference": reference, "message": "没有可核对的原文片段。"}
    try:
        record, _ = _read(workdir, run_id, spec["index"])
    except (OSError, ValueError):
        record = {}
    fingerprint = record.get(spec["fingerprint"])
    for filename in spec["files"]:
        try:
            snapshot, digest = _read(workdir, run_id, filename)
        except (OSError, ValueError):
            continue
        claims = snapshot.get(spec["collection"])
        claim = claims.get(reference) if isinstance(claims, dict) else None
        if (fingerprint and snapshot.get(spec["fingerprint"]) == fingerprint
                and isinstance(claim, dict) and claim.get("ref") == reference
                and isinstance(claim.get("statement"), str)):
            return {"status": "archived_snapshot", "reference": reference, "claim": claim,
                    "snapshot_digest": digest, spec["fingerprint"]: fingerprint, "message": spec["notice"]}
    return {"status": "unavailable_or_stale", "reference": reference,
            "message": "原文快照不可用或版本已变化，请在原插件中核对。"}
