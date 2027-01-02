"""Merge session resource updates without duplicating uploads or mounts."""

from __future__ import annotations

from typing import Any


def merge_resource_items(
    current: list[dict[str, Any]],
    incoming: list[dict[str, Any]],
    *,
    key_fields: tuple[str, ...],
) -> list[dict[str, Any]]:
    deduped: dict[str, dict[str, Any]] = {}
    for item in [*(current or []), *(incoming or [])]:
        if not isinstance(item, dict):
            continue
        key = ""
        for field in key_fields:
            key = str(item.get(field) or "").strip()
            if key:
                break
        if not key:
            continue
        deduped[key] = dict(item)
    return list(deduped.values())


def merge_resource_context_patch(
    existing: dict[str, Any],
    patch: dict[str, Any],
) -> dict[str, Any]:
    if not isinstance(patch, dict) or not patch:
        return dict(existing or {})

    merged = dict(existing or {})
    if isinstance(patch.get("uploaded_files"), list):
        merged["uploaded_files"] = merge_resource_items(
            list(merged.get("uploaded_files") or []),
            list(patch.get("uploaded_files") or []),
            key_fields=("container_path", "path", "source_path"),
        )
    if isinstance(patch.get("external_mounts"), list):
        merged["external_mounts"] = merge_resource_items(
            list(merged.get("external_mounts") or []),
            list(patch.get("external_mounts") or []),
            key_fields=("container_path", "source_path"),
        )

    for key, value in patch.items():
        if key in {"uploaded_files", "external_mounts"}:
            continue
        merged[key] = value
    return merged
