"""Persistent memory manager.

Stores long-term memory in `.tcode/memory.json` under the workspace.

This version supports both:
- legacy append-only text memories
- structured memories with lightweight embedding retrieval
"""

import json
import os
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from ..atomic_storage import atomic_write_json, file_transaction

from .filters import apply_memory_filters
from .budget import compact_once, delete_record, enforce_memory_budget, load_bounded, publish_records
from .retention import collect, publication_guard
from .indexing import (
    ensure_vector_index,
    persistent_memory_record,
    store_version,
)
from .levels import build_l0_summary, build_l1_overview, build_l2_detail, project_level
from .recall import index_text_getter, select
from .usage import prune
from .retriever import build_search_text
from . import lineage
from .schema import STRUCTURED_MEMORY_KEYS, normalize_structured_fields


@dataclass
class MemoryEntry:
    id: str
    content: str
    tags: list[str]
    created_at: str
    updated_at: str
    source: str = "agent"
    task_type: str = ""
    goal: str = ""
    constraints: list[str] = None
    decision: str = ""
    outcome: str = ""
    confidence: float = 0.0
    toolchain: list[str] = None
    failure_reason: str = ""
    embedding: list[float] = None
    search_text: str = ""
    l0_summary: str = ""
    l1_overview: str = ""
    l2_detail: str = ""
    revision_ref: str = ""
    idempotency_digests: list[str] = field(default_factory=list)

    expires_at: str = ""
    previous_revision: str = ""

    def __post_init__(self):
        if self.constraints is None:
            self.constraints = []
        if self.toolchain is None:
            self.toolchain = []
        if self.embedding is None:
            self.embedding = []


def _memory_max_entries() -> int:
    try:
        return max(2, min(100_000, int(os.environ.get("TCODE_MEMORY_MAX_ENTRIES", "1000") or "1000")))
    except Exception:
        return 1000


def _memory_auto_compact_enabled() -> bool:
    raw = str(os.environ.get("TCODE_MEMORY_AUTO_COMPACT", "1") or "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


class MemoryManager:
    """Simple persistent memory storage."""

    @classmethod
    def _resolve_workdir(cls, workdir: Optional[str]) -> str:
        return lineage.root(workdir)

    @classmethod
    def _memory_path(cls, workdir: Optional[str]) -> str:
        base = cls._resolve_workdir(workdir)
        return os.path.join(base, ".tcode", "memory.json")

    @classmethod
    def _vector_base_path(cls, workdir: Optional[str]) -> Path:
        return Path(cls._memory_path(workdir))

    @classmethod
    def _ensure_store(cls, workdir: Optional[str]):
        path = cls._memory_path(workdir)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with file_transaction(path):
            if not os.path.exists(path):
                atomic_write_json(path, [])

    @classmethod
    def _locked_save(cls, memories: list[MemoryEntry], workdir: Optional[str]):
        cls._ensure_store(workdir)
        path = cls._memory_path(workdir)
        with file_transaction(path), publication_guard(workdir):
            lineage.visible(memories, path, workdir, strict=True)
            memories = cls._compact_to_limit(memories, workdir)
            memories = enforce_memory_budget(memories, path)
            data = [persistent_memory_record(m) for m in memories]
            atomic_write_json(path, data)
            prune(path, memories)
            return memories, store_version(path)

    @classmethod
    def _deserialize(cls, raw: list) -> list[MemoryEntry]:
        result: list[MemoryEntry] = []
        for item in raw if isinstance(raw, list) else []:
            try:
                result.append(
                    MemoryEntry(
                        id=str(item.get("id", "")),
                        content=str(item.get("content", "")).strip(),
                        tags=list(item.get("tags", [])) if isinstance(item.get("tags", []), list) else [],
                        created_at=str(item.get("created_at", "")),
                        updated_at=str(item.get("updated_at", "")),
                        source=str(item.get("source", "agent")),
                        task_type=str(item.get("task_type", "")),
                        goal=str(item.get("goal", "")),
                        constraints=list(item.get("constraints", [])) if isinstance(item.get("constraints", []), list) else [],
                        decision=str(item.get("decision", "")),
                        outcome=str(item.get("outcome", "")),
                        confidence=float(item.get("confidence", 0.0) or 0.0),
                        toolchain=list(item.get("toolchain", [])) if isinstance(item.get("toolchain", []), list) else [],
                        failure_reason=str(item.get("failure_reason", "")),
                        embedding=[],
                        search_text=str(item.get("search_text", "")),
                        l0_summary=str(item.get("l0_summary", "")),
                        l1_overview=str(item.get("l1_overview", "")),
                        revision_ref=str(item.get("revision_ref") or ""),
                        expires_at=str(item.get("expires_at") or ""),
                        previous_revision=str(item.get("previous_revision") or ""),
                        idempotency_digests=list(item.get("idempotency_digests") or []),
                        l2_detail=str(item.get("l2_detail", "")),
                    )
                )
            except Exception:
                continue
        return [x for x in result if x.id and x.content]

    @classmethod
    def load(cls, workdir: Optional[str] = None) -> list[MemoryEntry]:
        cls._ensure_store(workdir)
        path = cls._memory_path(workdir)
        with file_transaction(path):
            final = load_bounded(cls, path, workdir, "global", lambda rows: cls._compact_to_limit(rows, workdir))
            version = store_version(path)
        cls._rebuild_vector_index(final, workdir, expected_version=version)
        return final

    @classmethod
    def _compact_to_limit(cls, memories, workdir):
        if _memory_auto_compact_enabled():
            while len(memories) > _memory_max_entries():
                compacted = cls._maybe_compact(memories, workdir)
                if len(compacted) >= len(memories):
                    break
                memories = compacted
        return memories

    @classmethod
    def save(cls, memories: list[MemoryEntry], workdir: Optional[str] = None):
        memories, version = cls._locked_save(memories, workdir)
        cls._rebuild_vector_index(memories, workdir, expected_version=version)

    @classmethod
    def _maybe_compact(
        cls,
        memories: list[MemoryEntry],
        workdir: Optional[str] = None,
    ) -> list[MemoryEntry]:
        max_entries = _memory_max_entries()
        if len(memories) <= max_entries:
            return memories

        return compact_once(memories, cls._memory_path(workdir), workdir, cls._merge_pair)

    @classmethod
    def _merge_pair(cls, left: MemoryEntry, right: MemoryEntry, *, workdir: str) -> MemoryEntry:
        merged_content = left.content if left.content == right.content else (
            f"{left.content}\n"
            f"[merged from {left.id[:8]} + {right.id[:8]}] "
            f"{right.content}"
        )
        merged_tags = list(dict.fromkeys(left.tags + right.tags))
        now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        merged = MemoryEntry(
            id=str(uuid.uuid4()),
            content=merged_content,
            tags=merged_tags,
            created_at=left.created_at,
            updated_at=now,
            source=f"{left.source},{right.source}",
            task_type=left.task_type or right.task_type,
            goal=left.goal or right.goal,
            constraints=list(dict.fromkeys(left.constraints + right.constraints)),
            decision="\n".join(dict.fromkeys(filter(None, [left.decision, right.decision]))),
            outcome="\n".join(dict.fromkeys(filter(None, [left.outcome, right.outcome]))),
            confidence=min(left.confidence, right.confidence),
            toolchain=list(dict.fromkeys(left.toolchain + right.toolchain)),
            failure_reason="\n".join(dict.fromkeys(filter(None, [left.failure_reason, right.failure_reason]))),
            embedding=[],
            idempotency_digests=list(dict.fromkeys(lineage.idempotency_keys(left) + lineage.idempotency_keys(right))),
            l0_summary=build_l0_summary(
                task_type=left.task_type or right.task_type,
                goal=left.goal or right.goal,
                outcome=merged_content[:200],
                confidence=min(left.confidence, right.confidence),
                failure_reason="",
            ),
            l2_detail=merged_content,
        )
        merged.search_text = build_search_text(content=merged.content, tags=merged.tags, fields={key: getattr(merged, key) for key in STRUCTURED_MEMORY_KEYS})
        merged.l1_overview = build_l1_overview(
            constraints=merged.constraints, decision=merged.decision,
            toolchain=merged.toolchain, tags=merged.tags, source=merged.source,
        )

        return lineage.merge(merged, left, right, workdir)

    @classmethod
    def _compact_now(cls, workdir: Optional[str] = None) -> int:
        """Force one compaction without a read/modify/write race."""
        def compact(items):
            compacted = cls._maybe_compact(items, workdir)
            return compacted, len(items) - len(compacted)

        return cls.maintain(workdir, compact)

    @classmethod
    def maintain(cls, workdir, transform):
        """Hold one data lock for manual merge/archive, including validation and publication."""
        path = Path(cls._memory_path(workdir))
        with file_transaction(path), publication_guard(workdir):
            raw = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
            parsed = cls._deserialize(raw)
            if not isinstance(raw, list) or len(parsed) != len(raw):
                raise ValueError("Invalid memory store, refusing maintenance")
            active, quarantined = lineage.partition(parsed, path, workdir)
            updated, report = transform(active)
            if updated == active:
                return report
            lineage.visible(updated, path, workdir, strict=True)
            updated = enforce_memory_budget(updated, path)
            publish_records(path, updated, parsed, raw, quarantined)
            version = store_version(path)
        cls._rebuild_vector_index(updated, workdir, expected_version=version)
        return report

    @classmethod
    def _rebuild_vector_index(
        cls,
        memories: list[MemoryEntry],
        workdir: Optional[str] = None,
        *,
        force: bool = False,
        expected_version: tuple[int, int, int, int] | None = None,
    ):
        try:
            return ensure_vector_index(
                memories,
                base_path=cls._vector_base_path(workdir),
                workdir=workdir,
                id_getter=lambda item: item.id,
                text_getter=index_text_getter(workdir),
                force=force, expected_version=expected_version,
            )
        finally:
            for item in memories:
                item.embedding = []

    @classmethod
    def add(
        cls,
        content: str,
        tags: Optional[list[str]] = None,
        workdir: Optional[str] = None,
        source: str = "agent",
        structured: Optional[dict] = None,
        *, _transfer=None,
    ) -> MemoryEntry:
        entry, _ = cls._publish(content, tags, workdir, source, structured, _transfer=_transfer)
        return entry

    @classmethod
    def _publish(
        cls,
        content: str,
        tags: Optional[list[str]] = None,
        workdir: Optional[str] = None,
        source: str = "agent",
        structured: Optional[dict] = None,
        *, _transfer=None, _idempotency_digest="", _edit=None, expires_at="", _explicit=False,
    ) -> tuple[MemoryEntry, bool]:
        text = (content or "").strip()
        if not text:
            raise ValueError("Memory content cannot be empty")

        normalized = normalize_structured_fields(structured or {})
        search_text = build_search_text(content=text, tags=tags or [], fields=normalized)

        now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        entry = MemoryEntry(
            id=str(uuid.uuid4()),
            content=text,
            tags=[t.strip() for t in (tags or []) if str(t).strip()],
            created_at=now,
            updated_at=now,
            source=source,
            idempotency_digests=[_idempotency_digest] if _idempotency_digest else [],
            expires_at=lineage.normalize_expiry(expires_at),
            task_type=normalized["task_type"],
            goal=normalized["goal"],
            constraints=normalized["constraints"],
            decision=normalized["decision"],
            outcome=normalized["outcome"],
            confidence=normalized["confidence"],
            toolchain=normalized["toolchain"],
            failure_reason=normalized["failure_reason"],
            embedding=[],
            search_text=search_text,
            l0_summary=build_l0_summary(
                task_type=normalized["task_type"],
                goal=normalized["goal"],
                outcome=normalized["outcome"] or text,
                confidence=normalized["confidence"],
                failure_reason=normalized["failure_reason"],
            ),
            l1_overview=build_l1_overview(
                constraints=normalized["constraints"],
                decision=normalized["decision"],
                toolchain=normalized["toolchain"],
                tags=[t.strip() for t in (tags or []) if str(t).strip()],
                source=source,
            ),
            l2_detail=build_l2_detail(content=text, outcome=normalized["outcome"] or text),
        )

        path = cls._memory_path(workdir)
        if _edit is None:
            cls._ensure_store(workdir)
        elif not Path(path).is_file():
            raise ValueError("memory_revision_changed")
        with file_transaction(path), publication_guard(workdir):
            if _edit is not None and not Path(path).is_file():
                raise ValueError("memory_revision_changed")
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if not isinstance(raw, list):
                raise ValueError("Memory store is damaged; refusing to overwrite existing data")
            records = raw
            parsed = cls._deserialize(records)
            if len(parsed) != len(records):
                raise ValueError("Invalid memory record")
            memories, isolated = lineage.partition(parsed, path, workdir)
            if _explicit:
                from .conventions import convention, matches, plain_entry
                rule = convention(text)
                candidates = [item for item in memories if matches(item, rule, text)]
                expected = [_edit["id"]] if _edit else []
                # Cover concurrent inserts and hooks that filtered a conflicting
                # row from the earlier read. prepare_edit checks the revision.
                if [item.id for item in candidates] != expected:
                    raise ValueError("memory_revision_changed")
                if any(lineage.is_linked(item) or item.expires_at or not plain_entry(item) for item in candidates):
                    raise ValueError("memory_lifetime_mismatch")
            if _idempotency_digest:
                for previous in memories:
                    if _idempotency_digest in lineage.idempotency_keys(previous):
                        return previous, False
            if _transfer and any(item.id == _transfer["target"] for item in parsed):
                raise ValueError("memory_target_unavailable")
            previous = lineage.prepare_edit(memories, entry, _edit, path=path, workdir=workdir)
            memories.append(lineage.bind(entry, path, workdir, transfer=_transfer, previous=previous))
            memories = cls._compact_to_limit(memories, workdir)
            memories = enforce_memory_budget(memories, path)
            saved = next(item for item in memories if item.id == entry.id)
            publish_records(path, memories, parsed, raw, isolated)
            version = store_version(path)
        cls._rebuild_vector_index(memories, workdir, expected_version=version)
        collect(workdir)
        return saved, previous is None

    @classmethod
    def add_structured(
        cls,
        *,
        workdir: Optional[str] = None,
        source: str = "agent",
        tags: Optional[list[str]] = None,
        **fields,
    ) -> MemoryEntry:
        normalized = normalize_structured_fields(fields)
        content = normalized["outcome"] or normalized["decision"] or normalized["goal"]
        return cls.add(
            content=content,
            tags=tags or [],
            workdir=workdir,
            source=source,
            structured=normalized,
        )

    @classmethod
    def query(
        cls,
        workdir: Optional[str] = None,
        query: Optional[str] = None,
        limit: int = 20,
        level: str = "l1",
        filters: Optional[dict] = None,
    ) -> list[MemoryEntry]:
        memories = cls.load(workdir)
        memories = apply_memory_filters(memories, filters)
        ranked = select(cls, memories, query, limit,
                        base=cls._vector_base_path(workdir), workdir=workdir)
        return project_level(ranked, level)

    @classmethod
    def query_related(
        cls,
        *,
        workdir: Optional[str] = None,
        task_type: Optional[str] = None,
        goal: Optional[str] = None,
        query: Optional[str] = None,
        limit: int = 10,
        level: str = "l1",
        filters: Optional[dict] = None,
    ) -> list[MemoryEntry]:
        memories = cls.load(workdir)
        if task_type:
            memories = [
                m for m in memories
                if not m.task_type or m.task_type == task_type or task_type.lower() in m.task_type.lower()
            ]
        memories = apply_memory_filters(memories, filters)
        query_text = " ".join([part for part in [task_type or "", goal or "", query or ""] if part]).strip()
        ranked = select(cls, memories, query_text, limit,
                        base=cls._vector_base_path(workdir), workdir=workdir)
        return project_level(ranked, level)

    _apply_level = staticmethod(project_level)

    @classmethod
    def delete(cls, memory_id: str, workdir: Optional[str] = None) -> bool:
        cls._ensure_store(workdir)
        path = cls._memory_path(workdir)
        with file_transaction(path), publication_guard(workdir):
            active = delete_record(cls, path, workdir, memory_id)
            version = store_version(path)
        if active is None:
            return False
        cls._rebuild_vector_index(active, workdir, expected_version=version)
        return True

    @classmethod
    def get(
        cls,
        memory_id: str,
        *,
        workdir: Optional[str] = None,
        level: str = "l2",
    ) -> Optional[MemoryEntry]:
        for item in cls.load(workdir):
            if item.id != memory_id:
                continue
            return cls._apply_level([item], level)[0]
        return None

    @classmethod
    def render_prompt_context(cls, workdir: Optional[str] = None, limit: int = 10) -> str:
        items = cls.query(workdir=workdir, limit=limit, level="l0")
        if not items:
            return ""

        lines = []
        for item in items:
            tag_text = f" [tags: {', '.join(item.tags)}]" if item.tags else ""
            structured_bits = []
            for key in STRUCTURED_MEMORY_KEYS:
                value = getattr(item, key, None)
                if isinstance(value, list) and value:
                    structured_bits.append(f"{key}={', '.join(str(v) for v in value)}")
                elif isinstance(value, (str, float)) and value not in {"", 0.0}:
                    structured_bits.append(f"{key}={value}")
            suffix = f" | {'; '.join(structured_bits)}" if structured_bits else ""
            lines.append(f"- {item.content}{tag_text}{suffix}")
        return "\n".join(lines)
