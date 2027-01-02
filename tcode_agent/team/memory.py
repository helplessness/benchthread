"""Team-scoped persistent memory.

Each team (identified by team_id = manager's session_id) has its own memory file:
  .tcode/teams/{team_id}_memory.json

This allows different Manager sessions to maintain isolated long-term memory
(decisions, worker results, project context) that persists across conversations.
"""

import json
import os

from ..memory import lineage
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from ..atomic_storage import atomic_write_json, file_transaction
from ..memory.filters import apply_memory_filters
from ..memory.budget import compact_once, delete_record, enforce_memory_budget, load_bounded, publish_records
from ..memory.retention import collect, publication_guard
from ..memory.indexing import (
    ensure_vector_index,
    persistent_memory_record,
    store_version,
)
from ..memory.levels import build_l0_summary, build_l1_overview, build_l2_detail, project_level
from ..memory.recall import index_text_getter, select
from ..memory.usage import prune
from ..memory.retriever import build_search_text
from ..memory.schema import STRUCTURED_MEMORY_KEYS, normalize_structured_fields


@dataclass
class TeamMemoryEntry:
    id: str
    content: str
    tags: list
    created_at: str
    source: str = "manager"  # "manager" | "worker:<name>" | "auto"
    task_type: str = ""
    goal: str = ""
    constraints: list = None
    decision: str = ""
    outcome: str = ""
    confidence: float = 0.0
    toolchain: list = None
    failure_reason: str = ""
    embedding: list = None
    search_text: str = ""
    l0_summary: str = ""
    l1_overview: str = ""
    l2_detail: str = ""
    revision_ref: str = ""
    idempotency_digests: list[str] = field(default_factory=list)

    updated_at: Optional[str] = None
    expires_at: str = ""
    previous_revision: str = ""

    def __post_init__(self):
        if self.constraints is None:
            self.constraints = []
        if self.toolchain is None:
            self.toolchain = []
        if self.embedding is None:
            self.embedding = []


class TeamMemoryManager:
    """Persistent memory scoped to a specific team (manager session).

    For fixed team workers, use a stable runtime:member memory key
    so each worker accumulates their own knowledge across all sessions.
    """

    MEMORY_SCOPE_KIND = "team"
    DEFAULT_MAX_ENTRIES = 500

    @classmethod
    def _max_entries(cls) -> int:
        name = f"TCODE_{cls.MEMORY_SCOPE_KIND.upper()}_MEMORY_MAX_ENTRIES"
        try:
            return max(2, min(100_000, int(os.environ.get(name, cls.DEFAULT_MAX_ENTRIES))))
        except Exception:
            return cls.DEFAULT_MAX_ENTRIES

    @classmethod
    def _auto_compact_enabled(cls) -> bool:
        default = os.environ.get("TCODE_SCOPED_MEMORY_AUTO_COMPACT", "1")
        name = f"TCODE_{cls.MEMORY_SCOPE_KIND.upper()}_MEMORY_AUTO_COMPACT"
        raw = str(os.environ.get(name, default) or "1").strip().lower()
        return raw not in {"0", "false", "no", "off"}

    @classmethod
    def _path(cls, team_id: str, workdir: str) -> str:
        base = lineage.root(workdir)
        # Colons in key are replaced with '__' to avoid filesystem issues
        safe_key = lineage.scope_key(team_id)
        return os.path.join(base, ".tcode", "teams", f"{safe_key}_memory.json")

    @classmethod
    def _vector_base_path(cls, team_id: str, workdir: str) -> Path:
        return Path(cls._path(team_id, workdir))

    @classmethod
    def _ensure(cls, team_id: str, workdir: str) -> None:
        path = cls._path(team_id, workdir)
        with file_transaction(path):
            if not os.path.exists(path):
                atomic_write_json(path, [])

    @staticmethod
    def _read_records(path: str) -> list:
        with open(path, encoding="utf-8") as stream:
            raw = json.load(stream)
        if not isinstance(raw, list):
            raise ValueError(f"Invalid memory store: {path}")
        return raw

    @classmethod
    def load(cls, team_id: str, workdir: str) -> list:
        cls._ensure(team_id, workdir)
        path = cls._path(team_id, workdir)
        with file_transaction(path):
            final = load_bounded(cls, path, workdir, cls.MEMORY_SCOPE_KIND,
                                 lambda rows: cls._compact_to_limit(rows, workdir=workdir, path=path))
            version = store_version(path)
        cls._rebuild_vector_index(final, team_id, workdir, expected_version=version)
        return final

    @classmethod
    def _deserialize(cls, raw: list) -> list[TeamMemoryEntry]:
        result: list[TeamMemoryEntry] = []
        for item in raw if isinstance(raw, list) else []:
            try:
                result.append(TeamMemoryEntry(
                    id=str(item.get("id", "")),
                    content=str(item.get("content", "")).strip(),
                    tags=list(item.get("tags", [])),
                    created_at=str(item.get("created_at", "")),
                    source=str(item.get("source", "manager")),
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
                    updated_at=item.get("updated_at") or None,
                    idempotency_digests=list(item.get("idempotency_digests") or []),
                    l2_detail=str(item.get("l2_detail", "")),
                ))
            except Exception:
                continue
        return [x for x in result if x.id and x.content]

    @classmethod
    def _save(cls, entries: list, team_id: str, workdir: str) -> list:
        cls._ensure(team_id, workdir)
        path = cls._path(team_id, workdir)
        with file_transaction(path), publication_guard(workdir):
            lineage.visible(entries, path, workdir, strict=True)
            persisted = cls._compact_to_limit(entries, workdir=workdir, path=path)
            lineage.visible(persisted, path, workdir, strict=True)
            persisted = enforce_memory_budget(persisted, path, cls.MEMORY_SCOPE_KIND)
            atomic_write_json(path, [persistent_memory_record(e) for e in persisted])
            prune(path, persisted)
            version = store_version(path)
        cls._rebuild_vector_index(persisted, team_id, workdir, expected_version=version)
        return persisted

    @classmethod
    def _rebuild_vector_index(
        cls,
        entries: list,
        team_id: str,
        workdir: str,
        *,
        force: bool = False,
        expected_version: tuple[int, int, int, int] | None = None,
    ) -> None:
        try:
            ensure_vector_index(
                entries,
                base_path=cls._vector_base_path(team_id, workdir),
                workdir=workdir,
                id_getter=lambda item: item.id,
                text_getter=index_text_getter(workdir),
                force=force, expected_version=expected_version,
            )
        except Exception:
            pass
        finally:
            for item in entries:
                item.embedding = []

    @staticmethod
    def _merge_text(left: str, right: str) -> str:
        values = [value.strip() for value in (left, right) if str(value or "").strip()]
        return "\n".join(dict.fromkeys(values))

    @classmethod
    def _merge_pair(
        cls,
        left: TeamMemoryEntry,
        right: TeamMemoryEntry,
        *,
        workdir: str,
    ) -> TeamMemoryEntry:
        content = left.content if left.content == right.content else (
            f"{left.content}\n"
            f"[auto-merged {left.id[:8]} + {right.id[:8]}]\n"
            f"{right.content}"
        )
        tags = list(dict.fromkeys([*left.tags, *right.tags, "auto-compacted"]))
        constraints = list(dict.fromkeys([*left.constraints, *right.constraints]))
        toolchain = list(dict.fromkeys([*left.toolchain, *right.toolchain]))
        task_type = cls._merge_text(left.task_type, right.task_type)
        goal = cls._merge_text(left.goal, right.goal)
        decision = cls._merge_text(left.decision, right.decision)
        outcome = cls._merge_text(left.outcome, right.outcome)
        failure_reason = cls._merge_text(left.failure_reason, right.failure_reason)
        source = "auto_compact"
        fields = {
            "task_type": task_type,
            "goal": goal,
            "constraints": constraints,
            "decision": decision,
            "outcome": outcome,
            "toolchain": toolchain,
            "failure_reason": failure_reason,
        }
        search_text = build_search_text(content=content, tags=tags, fields=fields)
        output = TeamMemoryEntry(
            id=str(uuid.uuid4()),
            content=content,
            tags=tags,
            created_at=min(left.created_at, right.created_at),
            source=source,
            idempotency_digests=list(dict.fromkeys(lineage.idempotency_keys(left) + lineage.idempotency_keys(right))),
            task_type=task_type,
            goal=goal,
            constraints=constraints,
            decision=decision,
            outcome=outcome,
            confidence=max(left.confidence, right.confidence),
            toolchain=toolchain,
            failure_reason=failure_reason,
            embedding=[],
            search_text=search_text,
            l0_summary=build_l0_summary(
                task_type=task_type,
                goal=goal,
                outcome=outcome or content,
                confidence=max(left.confidence, right.confidence),
                failure_reason=failure_reason,
            ),
            l1_overview=build_l1_overview(
                constraints=constraints,
                decision=decision,
                toolchain=toolchain,
                tags=tags,
                source=source,
            ),
            l2_detail=build_l2_detail(content=content, outcome=outcome or content),
        )

        return lineage.merge(output, left, right, workdir)

    @classmethod
    def _compact_to_limit(cls, entries: list, *, workdir: str, path: str) -> list:
        result = list(entries)
        if not cls._auto_compact_enabled():
            return result
        limit = cls._max_entries()
        while len(result) > limit:
            result = compact_once(result, path, workdir, cls._merge_pair)
        return result

    @classmethod
    def add(
        cls,
        team_id: str,
        workdir: str,
        content: str,
        tags: Optional[list] = None,
        source: str = "manager",
        structured: Optional[dict] = None,
        *, _transfer=None,
    ) -> TeamMemoryEntry:
        entry, _ = cls._publish(team_id, workdir, content, tags, source, structured, _transfer=_transfer)
        return entry

    @classmethod
    def _publish(
        cls,
        team_id: str,
        workdir: str,
        content: str,
        tags: Optional[list] = None,
        source: str = "manager",
        structured: Optional[dict] = None,
        *, _transfer=None, _idempotency_digest="", _edit=None, expires_at="",
    ) -> tuple[TeamMemoryEntry, bool]:
        text = (content or "").strip()
        if not text:
            raise ValueError("Memory content cannot be empty")
        normalized = normalize_structured_fields(structured or {})
        search_text = build_search_text(content=text, tags=tags or [], fields=normalized)
        entry = TeamMemoryEntry(
            id=str(uuid.uuid4()),
            content=text,
            tags=[t.strip() for t in (tags or []) if str(t).strip()],
            created_at=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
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
        path = cls._path(team_id, workdir)
        if _edit is None:
            cls._ensure(team_id, workdir)
        elif not Path(path).is_file():
            raise ValueError("memory_revision_changed")
        with file_transaction(path), publication_guard(workdir):
            if _edit is not None and not Path(path).is_file():
                raise ValueError("memory_revision_changed")
            raw = cls._read_records(path)
            parsed = cls._deserialize(raw)
            if len(parsed) != len(raw):
                raise ValueError("Invalid memory record")
            entries, isolated = lineage.partition(parsed, path, workdir)
            if _idempotency_digest:
                for previous in entries:
                    if _idempotency_digest in lineage.idempotency_keys(previous):
                        return previous, False
            if _transfer and any(item.id == _transfer["target"] for item in parsed):
                raise ValueError("memory_target_unavailable")
            previous = lineage.prepare_edit(entries, entry, _edit, path=path, workdir=workdir)
            entries.append(lineage.bind(entry, path, workdir, transfer=_transfer, previous=previous))
            entries = cls._compact_to_limit(entries, workdir=workdir, path=path)
            entries = enforce_memory_budget(entries, path, cls.MEMORY_SCOPE_KIND)
            saved = next(item for item in entries if item.id == entry.id)
            publish_records(path, entries, parsed, raw, isolated)
            version = store_version(path)
        cls._rebuild_vector_index(entries, team_id, workdir, expected_version=version)
        collect(workdir)
        return saved, previous is None

    @classmethod
    def add_structured(
        cls,
        *,
        team_id: str,
        workdir: str,
        source: str = "manager",
        tags: Optional[list] = None,
        **fields,
    ) -> TeamMemoryEntry:
        normalized = normalize_structured_fields(fields)
        content = normalized["outcome"] or normalized["decision"] or normalized["goal"]
        return cls.add(
            team_id=team_id,
            workdir=workdir,
            content=content,
            tags=tags or [],
            source=source,
            structured=normalized,
        )

    @classmethod
    def query(cls, team_id: str, workdir: str, query: Optional[str] = None, limit: int = 30, level: str = "l1", filters: Optional[dict] = None) -> list:
        entries = cls.load(team_id, workdir)
        entries = apply_memory_filters(entries, filters)
        ranked = select(cls, entries, query, limit,
                        base=cls._vector_base_path(team_id, workdir), workdir=workdir)
        return project_level(ranked, level)

    @classmethod
    def query_related(
        cls,
        team_id: str,
        workdir: str,
        *,
        task_type: Optional[str] = None,
        goal: Optional[str] = None,
        query: Optional[str] = None,
        limit: int = 10,
        level: str = "l1",
        filters: Optional[dict] = None,
        defer_hits: bool = False,
    ) -> list:
        entries = cls.load(team_id, workdir)
        if task_type:
            entries = [
                e for e in entries
                if not e.task_type or e.task_type == task_type or task_type.lower() in e.task_type.lower()
            ]
        entries = apply_memory_filters(entries, filters)
        query_text = " ".join(part for part in [task_type or "", goal or "", query or ""] if part).strip()
        ranked = select(cls, entries, query_text, limit, defer_hits=defer_hits,
                        base=cls._vector_base_path(team_id, workdir), workdir=workdir)
        return project_level(ranked, level)

    _apply_level = staticmethod(project_level)

    @classmethod
    def delete(cls, team_id: str, workdir: str, memory_id: str) -> bool:
        cls._ensure(team_id, workdir)
        path = cls._path(team_id, workdir)
        with file_transaction(path), publication_guard(workdir):
            active = delete_record(cls, path, workdir, memory_id)
            version = store_version(path)
        if active is None:
            return False
        cls._rebuild_vector_index(active, team_id, workdir, expected_version=version)
        return True

    @classmethod
    def get(cls, team_id: str, workdir: str, memory_id: str, level: str = "l2") -> Optional[TeamMemoryEntry]:
        for item in cls.load(team_id, workdir):
            if item.id != memory_id:
                continue
            return cls._apply_level([item], level)[0]
        return None

    @classmethod
    def render_context(cls, team_id: str, workdir: str, limit: int = 20) -> str:
        """Render team memories as a plain-text block for system prompt injection."""
        items = cls.query(team_id, workdir, limit=limit, level="l0")
        if not items:
            return ""
        lines = []
        for e in items:
            extra_bits = []
            for key in STRUCTURED_MEMORY_KEYS:
                value = getattr(e, key, None)
                if isinstance(value, list) and value:
                    extra_bits.append(f"{key}={', '.join(str(v) for v in value)}")
                elif isinstance(value, (str, float)) and value not in {"", 0.0}:
                    extra_bits.append(f"{key}={value}")
            tag_text = f"  (tags: {', '.join(e.tags)})" if e.tags else ""
            structured_text = f" | {'; '.join(extra_bits)}" if extra_bits else ""
            lines.append(f"[{e.source}] {e.content}{tag_text}{structured_text}")
        return "\n".join(lines)
