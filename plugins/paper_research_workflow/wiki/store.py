from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
import uuid
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

from tcode_agent.sqlite_runtime import connect as sqlite_connect

from .text_safety_bridge import (
    contains_pdf_control_code,
    find_valid_mutations,
)

from .markdown_sync import (
    CLAIMS_END,
    CLAIMS_START,
    parse_materialized_markdown,
    semantic_projection,
)
from .review import approval_hash, build_review_model, derive_selected_operations
from .entity_links import LINK, insert_links, mentions, reading_links
from .identity import entity_key
from . import measurements, provenance, review_identity, source_review
from .vector_index import PaperWikiVectorIndex


TOKEN_RE = re.compile(r"[A-Za-z0-9_.-]+|[\u4e00-\u9fff]+")
SLUG_RE = re.compile(r"[^A-Za-z0-9_.-]+")
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,180}$")
ALLOWED_PAGE_STATUS = {
    "draft",
    "pending_review",
    "canonical",
    "stale",
    "conflicting",
    "archived",
    "rebuilding",
}
ALLOWED_SUPPORT_STATUS = {
    "supported",
    "partially_supported",
    "conflicting",
    "manual_unverified",
    "retracted",
    "stale",
}
ALLOWED_PROPOSAL_OPERATIONS = {"upsert_page", "archive_page", "restore_page"}
ENTITY_FIELD_TYPES = {"text", "number", "integer", "boolean", "term"}
ALLOWED_EVIDENCE_RELATIONS = {"supports", "contradicts", "context_only"}
ENTITY_TYPE_ID_RE = re.compile(r"^[A-Za-z\u4e00-\u9fff][A-Za-z0-9_\u4e00-\u9fff-]{0,63}$")
DEFAULT_ENTITY_TYPE = "reading"
DEFAULT_ENTITY_TYPES = {
    "gene": "基因", "method": "方法", "mutation": "突变", "paper": "论文",
    "protein": "蛋白", DEFAULT_ENTITY_TYPE: "读物", "compound": "化合物",
}
LEGACY_DEFAULT_ENTITY_TYPES = (
    "concept", "topic", "substrate", "organism", "condition", "metric",
    "dataset", "comparison", "open_question",
)
INLINE_EVIDENCE_MARKER_RE = re.compile(r"\s*\[evidence:[^\]]+\]")
LEGACY_USER_NOTES_HEADING_RE = re.compile(r"(?m)^##[ \t]+用户笔记[ \t]*$")


class WikiError(RuntimeError):
    pass


class WikiNotFoundError(WikiError):
    pass


class WikiConflictError(WikiError):
    pass


class WikiValidationError(WikiError):
    pass


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _pretty_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def _apply_statement_corrections(page: dict, replacements: dict[str, str]) -> None:
    """Replace each original statement once, without rewriting Wiki link targets."""
    pattern = re.compile("|".join(map(re.escape, sorted(replacements, key=len, reverse=True))))

    def replace(text: str) -> str:
        return pattern.sub(lambda m: replacements[m[0]], text)

    def correct_line(line: str) -> str:
        if not LINK.search(line):
            return replace(line)
        # Compare with the visible text so a statement spanning a link is
        # corrected too. Keep the markup when the replacement fits inside it.
        visible = replace(LINK.sub(r"\1", line))
        parts, start = [], 0
        for link in LINK.finditer(line):
            parts.extend((replace(line[start:link.start()]), f"[{replace(link[1])}](wiki:{link[2]})"))
            start = link.end()
        linked = "".join([*parts, replace(line[start:])])
        return linked if LINK.sub(r"\1", linked) == visible else visible

    page["summary"] = correct_line(page.get("summary") or "")
    page["content"] = "\n".join(map(correct_line, (page.get("content") or "").splitlines()))


def _split_legacy_user_notes(content: str) -> tuple[str, str]:
    text = str(content or "")
    match = LEGACY_USER_NOTES_HEADING_RE.search(text)
    if match is None:
        return text.strip(), ""
    before = text[: match.start()].rstrip()
    remainder = text[match.end() :].lstrip("\r\n")
    next_heading = re.search(r"(?m)^#{1,2}[ \t]+", remainder)
    if next_heading is None:
        notes = remainder.strip()
        after = ""
    else:
        notes = remainder[: next_heading.start()].strip()
        after = remainder[next_heading.start() :].strip()
    machine_content = "\n\n".join(part for part in (before, after) if part).strip()
    if notes == "暂无用户笔记。":
        notes = ""
    return machine_content, notes


def _loads(value: Any, default: Any) -> Any:
    if value in (None, ""):
        return default
    try:
        return json.loads(str(value))
    except Exception:
        return default


def _safe_int(value: Any) -> int:
    """把外部字段安全转换为整数，非法值按零处理。"""

    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _strings(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [part.strip() for part in re.split(r"[,;\n]", value) if part.strip()]
    if not isinstance(value, (list, tuple, set)):
        return []
    result: list[str] = []
    for item in value:
        text = str(item or "").strip()
        if text and text not in result:
            result.append(text)
    return result


def _compiler_claim_matches_source_docs(
    claim: dict[str, Any],
    source_doc_ids: set[str],
) -> bool:
    if not source_doc_ids or str(claim.get("origin") or "") not in {
        "compiler",
        "paper_library",
    }:
        return False
    scope = dict(claim.get("scope") or {})
    scoped_doc_ids = _strings(
        [scope.get("source_doc_id"), *_strings(scope.get("source_doc_ids"))]
    )
    source_fact_id = str(scope.get("source_fact_id") or "").strip()
    evidence_ids = _strings(claim.get("evidence_ids"))
    return any(
        doc_id in scoped_doc_ids
        or source_fact_id == doc_id
        or source_fact_id.startswith(f"{doc_id}:")
        or any(evidence_id.startswith(f"paper:{doc_id}:") for evidence_id in evidence_ids)
        for doc_id in source_doc_ids
    )


def _slug(value: Any, fallback: str = "page") -> str:
    raw = str(value or "").strip().lower().replace(" ", "-")
    slug = SLUG_RE.sub("-", raw).strip(".-_")
    return slug[:96] or fallback


def _digest(value: Any) -> str:
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class PaperWikiStore:
    """Transactional Wiki state for one TCode workspace."""

    SCHEMA_VERSION = 5

    def __init__(
        self,
        *,
        library_root: Path,
        workdir: str,
        vector_search_enabled: bool = False,
        vector_index_min_pages: int = 1,
        vector_search_weight: float = 0.35,
        local_search_only: bool = False,
    ):
        self.library_root = Path(library_root).expanduser().resolve(strict=False)
        self.workdir = Path(workdir).expanduser().resolve(strict=False)
        self.root = self.library_root / "wiki"
        self.state_root = self.root / "state"
        self.pages_root = self.root / "pages"
        self.proposals_root = self.root / "proposals"
        self.revisions_root = self.root / "revisions"
        self.archive_root = self.root / "archive"
        self.exports_root = self.root / "exports"
        self.reports_root = self.root / "reports"
        self.index_root = self.root / "index"
        self.db_path = self.state_root / "wiki.sqlite3"
        self.local_search_only = local_search_only
        self.vector_search_enabled = bool(vector_search_enabled) and not local_search_only
        self.vector_index_min_pages = max(1, int(vector_index_min_pages))
        self.vector_search_weight = max(0.0, min(1.0, float(vector_search_weight)))
        self.vector_index = PaperWikiVectorIndex(
            index_root=self.index_root,
            workdir=self.workdir,
        )
        self._fts_available = False
        if local_search_only:
            connection = self._connect()
            try:
                self._fts_available = bool(connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='page_fts'"
                ).fetchone())
            finally:
                connection.close()
        else:
            self._initialize()

    def _library_document_exists(self, doc_id: str) -> bool:
        """Resolve both legacy and versioned Paper Library record layouts."""

        normalized_doc_id = str(doc_id or "").strip()
        if not normalized_doc_id:
            return False
        legacy_record = self.library_root / "docs" / normalized_doc_id / "record.json"
        if legacy_record.is_file():
            return True

        registry_path = self.library_root / "registry.json"
        try:
            registry = _loads(registry_path.read_text(encoding="utf-8"), {})
        except OSError:
            return False
        documents = registry.get("documents") if isinstance(registry, dict) else []
        for item in documents if isinstance(documents, list) else []:
            if not isinstance(item, dict) or str(item.get("doc_id") or "") != normalized_doc_id:
                continue
            artifacts = item.get("artifacts")
            artifacts = artifacts if isinstance(artifacts, dict) else {}
            raw_record_path = str(
                artifacts.get("record_path")
                or item.get("record_path")
                or ""
            ).strip()
            if not raw_record_path:
                return False
            raw_path = Path(raw_record_path).expanduser()
            candidates = [raw_path] if raw_path.is_absolute() else []
            if raw_record_path == "/workspace" or raw_record_path.startswith("/workspace/"):
                relative = raw_record_path[len("/workspace") :].lstrip("/")
                candidates.append(self.workdir / relative)
            elif not raw_path.is_absolute():
                candidates.extend((self.library_root / raw_path, self.workdir / raw_path))
            return any(path.resolve(strict=False).is_file() for path in candidates)
        return False

    def _connect(self) -> sqlite3.Connection:
        # Review workers and progress polling share the evidence store's
        # connection lifecycle guard (WAL close vs. Unix VFS open).
        if self.local_search_only:
            connection = sqlite_connect(self.db_path.as_uri() + "?mode=ro", uri=True, timeout=2, isolation_level=None)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only=ON")
            return connection
        connection = sqlite_connect(self.db_path, timeout=30, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=30000")
        try:
            connection.execute("PRAGMA journal_mode=WAL")
        except sqlite3.DatabaseError:
            pass
        return connection

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
            if getattr(connection, "_history_change", None):
                from tcode_agent.research import wake
                wake.emit(connection._history_change, workdir=self.workdir)
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _initialize(self) -> None:
        for path in (
            self.state_root,
            self.pages_root,
            self.proposals_root,
            self.revisions_root,
            self.archive_root,
            self.exports_root,
            self.reports_root,
            self.index_root,
        ):
            path.mkdir(parents=True, exist_ok=True)
        connection = self._connect()
        try:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS pages (
                    page_id TEXT PRIMARY KEY,
                    canonical_key TEXT NOT NULL UNIQUE,
                    page_type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    slug TEXT NOT NULL,
                    summary TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'canonical',
                    revision INTEGER NOT NULL DEFAULT 1,
                    content_hash TEXT NOT NULL,
                    aliases_json TEXT NOT NULL DEFAULT '[]',
                    source_doc_ids_json TEXT NOT NULL DEFAULT '[]',
                    evidence_ids_json TEXT NOT NULL DEFAULT '[]',
                    origin TEXT NOT NULL DEFAULT 'user',
                    created_by TEXT NOT NULL DEFAULT '',
                    updated_by TEXT NOT NULL DEFAULT '',
                    markdown_path TEXT NOT NULL DEFAULT '',
                    materialized_hash TEXT NOT NULL DEFAULT '',
                    materialized_at TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    archived_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_wiki_pages_status_type
                    ON pages(status, page_type, updated_at DESC);
                CREATE INDEX IF NOT EXISTS idx_wiki_pages_type_id ON pages(page_type, page_id);
                CREATE TABLE IF NOT EXISTS claims (
                    claim_id TEXT PRIMARY KEY,
                    page_id TEXT NOT NULL REFERENCES pages(page_id) ON DELETE CASCADE,
                    statement TEXT NOT NULL,
                    scope_json TEXT NOT NULL DEFAULT '{}',
                    evidence_ids_json TEXT NOT NULL DEFAULT '[]',
                    support_status TEXT NOT NULL DEFAULT 'manual_unverified',
                    confidence REAL NOT NULL DEFAULT 0,
                    origin TEXT NOT NULL DEFAULT 'user',
                    position INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_wiki_claims_page ON claims(page_id, position);
                CREATE INDEX IF NOT EXISTS idx_wiki_measurement_queue
                    ON claims(origin, json_extract(scope_json,'$.schema'), claim_id);
                CREATE TABLE IF NOT EXISTS file_source_rows (
                    row_id TEXT PRIMARY KEY,
                    source_id TEXT NOT NULL,
                    path TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    locator TEXT NOT NULL,
                    text TEXT NOT NULL,
                    sheet TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_file_source_rows_source
                    ON file_source_rows(source_id, path);
                CREATE VIRTUAL TABLE IF NOT EXISTS file_source_rows_fts
                    USING fts5(text, content='file_source_rows', content_rowid='rowid');
                CREATE TRIGGER IF NOT EXISTS file_source_rows_ai AFTER INSERT ON file_source_rows BEGIN
                    INSERT INTO file_source_rows_fts(rowid, text) VALUES (new.rowid, new.text);
                END;
                CREATE TRIGGER IF NOT EXISTS file_source_rows_ad AFTER DELETE ON file_source_rows BEGIN
                    INSERT INTO file_source_rows_fts(file_source_rows_fts, rowid, text)
                    VALUES ('delete', old.rowid, old.text);
                END;
                CREATE TRIGGER IF NOT EXISTS file_source_rows_au AFTER UPDATE ON file_source_rows BEGIN
                    INSERT INTO file_source_rows_fts(file_source_rows_fts, rowid, text)
                    VALUES ('delete', old.rowid, old.text);
                    INSERT INTO file_source_rows_fts(rowid, text) VALUES (new.rowid, new.text);
                END;
                CREATE TABLE IF NOT EXISTS page_user_notes (
                    page_id TEXT PRIMARY KEY REFERENCES pages(page_id) ON DELETE CASCADE,
                    content TEXT NOT NULL DEFAULT '',
                    revision INTEGER NOT NULL DEFAULT 0,
                    updated_by TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS claim_evidence (
                    claim_id TEXT NOT NULL REFERENCES claims(claim_id) ON DELETE CASCADE,
                    evidence_id TEXT NOT NULL,
                    relation TEXT NOT NULL DEFAULT 'supports',
                    support_strength REAL NOT NULL DEFAULT 1,
                    note TEXT NOT NULL DEFAULT '',
                    source_hash TEXT NOT NULL DEFAULT '',
                    verified_at TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(claim_id, evidence_id)
                );
                CREATE INDEX IF NOT EXISTS idx_wiki_claim_evidence_id
                    ON claim_evidence(evidence_id, relation);
                CREATE TABLE IF NOT EXISTS revisions (
                    revision_id TEXT PRIMARY KEY,
                    page_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    parent_revision INTEGER,
                    snapshot_json TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    origin TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(page_id, revision)
                );
                CREATE TABLE IF NOT EXISTS proposals (
                    proposal_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    trigger_kind TEXT NOT NULL,
                    trigger_doc_ids_json TEXT NOT NULL DEFAULT '[]',
                    base_revisions_json TEXT NOT NULL DEFAULT '{}',
                    operations_json TEXT NOT NULL,
                    validation_json TEXT NOT NULL DEFAULT '{}',
                    proposal_hash TEXT NOT NULL,
                    compiler_version TEXT NOT NULL DEFAULT '',
                    created_by TEXT NOT NULL DEFAULT '',
                    reviewed_by TEXT,
                    review_comment TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    reviewed_at TEXT,
                    applied_at TEXT,
                    review_selection_json TEXT NOT NULL DEFAULT '{}',
                    applied_operations_json TEXT NOT NULL DEFAULT '[]',
                    approval_hash TEXT NOT NULL DEFAULT '',
                    parent_proposal_id TEXT NOT NULL DEFAULT '',
                    superseded_by TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_wiki_proposals_status
                    ON proposals(status, updated_at DESC);
                CREATE INDEX IF NOT EXISTS idx_wiki_source_pending
                    ON proposals(json_extract(validation_json, '$.source_review.key'))
                    WHERE status='pending_review';
                CREATE TABLE IF NOT EXISTS events (
                    event_id TEXT PRIMARY KEY,
                    event_type TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    page_id TEXT,
                    proposal_id TEXT,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_wiki_events_proposal_type
                    ON events(proposal_id,event_type);
                CREATE INDEX IF NOT EXISTS idx_wiki_events_page
                    ON events(page_id, created_at DESC);
                CREATE TABLE IF NOT EXISTS dependencies (
                    page_id TEXT NOT NULL,
                    dependency_type TEXT NOT NULL,
                    dependency_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(page_id, dependency_type, dependency_id)
                );
                CREATE TABLE IF NOT EXISTS entity_relations (
                    relation_id TEXT PRIMARY KEY,
                    source_page_id TEXT NOT NULL REFERENCES pages(page_id) ON DELETE CASCADE,
                    predicate TEXT NOT NULL,
                    target_page_id TEXT,
                    target_name TEXT NOT NULL,
                    target_type TEXT NOT NULL,
                    evidence_ids_json TEXT NOT NULL DEFAULT '[]',
                    source_doc_id TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_wiki_relations_source
                    ON entity_relations(source_page_id, predicate);
                CREATE INDEX IF NOT EXISTS idx_wiki_relations_target
                    ON entity_relations(target_page_id, predicate);
                CREATE TABLE IF NOT EXISTS entity_types (
                    type_id TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL,
                    parent_type TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'approved',
                    schema_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS note_drafts (
                    page_id TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    content TEXT NOT NULL,
                    base_revision INTEGER NOT NULL,
                    revision INTEGER NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(page_id, actor)
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    job_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    progress REAL NOT NULL DEFAULT 0,
                    message TEXT NOT NULL DEFAULT '',
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    result_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            self._ensure_schema_columns(connection)
            connection.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
                (str(self.SCHEMA_VERSION),),
            )
            try:
                connection.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS page_fts USING fts5("
                    "page_id UNINDEXED, title, aliases, summary, content)"
                )
                self._fts_available = True
            except sqlite3.DatabaseError:
                self._fts_available = False
            self._seed_entity_types(connection)
            self._retire_legacy_entity_types(connection)
            self._backfill_claim_evidence(connection)
        finally:
            connection.close()
        self._migrate_v4_user_notes()
        source_review.migrate(self)

    def _ensure_schema_columns(self, connection: sqlite3.Connection) -> None:
        migrations = {
            "claim_evidence": {"source_version": "TEXT NOT NULL DEFAULT ''"},
            "pages": {
                "materialized_hash": "TEXT NOT NULL DEFAULT ''",
                "materialized_at": "TEXT NOT NULL DEFAULT ''",
            },
            "proposals": {
                "review_selection_json": "TEXT NOT NULL DEFAULT '{}'",
                "applied_operations_json": "TEXT NOT NULL DEFAULT '[]'",
                "approval_hash": "TEXT NOT NULL DEFAULT ''",
                "parent_proposal_id": "TEXT NOT NULL DEFAULT ''",
                "superseded_by": "TEXT NOT NULL DEFAULT ''",
            },
            "file_source_rows": {
                "title": "TEXT NOT NULL DEFAULT ''",
            },
        }
        for table, columns in migrations.items():
            existing = {
                str(row["name"])
                for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
            }
            for column, definition in columns.items():
                if column not in existing:
                    try:
                        connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
                    except sqlite3.OperationalError as exc:
                        # Store objects are created per request. Two first requests
                        # may race on the same additive migration; re-check before
                        # treating the duplicate-column result as a real failure.
                        refreshed = {
                            str(row["name"])
                            for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
                        }
                        if column not in refreshed:
                            raise exc

    def _backfill_claim_evidence(self, connection: sqlite3.Connection) -> None:
        """Materialize typed support links for claims created by Wiki v1."""

        if connection.execute(
            "SELECT 1 FROM meta WHERE key='claim_evidence_backfilled'"
        ).fetchone():
            return
        now = utc_now()
        rows = connection.execute(
            "SELECT claim_id,evidence_ids_json FROM claims"
        ).fetchall()
        for row in rows:
            for evidence_id in _strings(_loads(row["evidence_ids_json"], [])):
                connection.execute(
                    "INSERT OR IGNORE INTO claim_evidence("
                    "claim_id,evidence_id,relation,support_strength,verified_at) "
                    "VALUES(?,?,?,?,?)",
                    (row["claim_id"], evidence_id, "supports", 1.0, now),
                )
        connection.execute(
            "INSERT OR REPLACE INTO meta(key,value) VALUES('claim_evidence_backfilled', ?)",
            (now,),
        )

    def _migrate_v4_user_notes(self) -> None:
        """Move legacy note sections out of Agent content exactly once."""

        changed_page_ids: list[str] = []
        with self._transaction() as connection:
            if connection.execute(
                "SELECT 1 FROM meta WHERE key='page_user_notes_v4_migrated'"
            ).fetchone():
                return
            rows = connection.execute("SELECT * FROM pages ORDER BY page_id").fetchall()
            for row in rows:
                page = self._row_page(row) or {}
                page_id = str(page.get("page_id") or "")
                original_content = str(page.get("content") or "")
                machine_content, legacy_notes = _split_legacy_user_notes(original_content)
                machine_content = INLINE_EVIDENCE_MARKER_RE.sub("", machine_content).strip()
                now = utc_now()
                if legacy_notes:
                    connection.execute(
                        "INSERT OR IGNORE INTO page_user_notes("
                        "page_id,content,revision,updated_by,updated_at) VALUES(?,?,?,?,?)",
                        (page_id, legacy_notes, 1, "schema-v4-migration", now),
                    )
                if machine_content == original_content.strip():
                    continue
                claims = self._claims_for(connection, page_id)
                revision = int(page.get("revision") or 0) + 1
                fingerprint = _digest(
                    {
                        "page_type": page.get("page_type"),
                        "title": page.get("title"),
                        "summary": page.get("summary"),
                        "content": machine_content,
                        "status": page.get("status"),
                        "aliases": page.get("aliases") or [],
                        "source_doc_ids": page.get("source_doc_ids") or [],
                        "evidence_ids": page.get("evidence_ids") or [],
                        "claims": claims,
                    }
                )
                connection.execute(
                    "UPDATE pages SET content=?,revision=?,content_hash=?,updated_by=?,"
                    "updated_at=?,materialized_hash='',materialized_at='' WHERE page_id=?",
                    (
                        machine_content,
                        revision,
                        fingerprint,
                        "schema-v4-migration",
                        now,
                        page_id,
                    ),
                )
                migrated_page = self._page_in_connection(connection, page_id) or {}
                connection.execute(
                    "INSERT INTO revisions(revision_id,page_id,revision,parent_revision,"
                    "snapshot_json,actor,reason,origin,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        f"revision-{uuid.uuid4().hex}",
                        page_id,
                        revision,
                        revision - 1 or None,
                        _json(migrated_page),
                        "schema-v4-migration",
                        "separate_user_notes_from_agent_content",
                        "migration",
                        now,
                    ),
                )
                self._event(
                    connection,
                    "page_updated",
                    "schema-v4-migration",
                    page_id=page_id,
                    payload={
                        "revision": revision,
                        "reason": "separate_user_notes_from_agent_content",
                        "origin": "migration",
                    },
                )
                self._sync_fts(connection, migrated_page)
                self._mark_vector_dirty(connection)
                changed_page_ids.append(page_id)
            connection.execute(
                "INSERT OR REPLACE INTO meta(key,value) VALUES("
                "'page_user_notes_v4_migrated', ?)",
                (utc_now(),),
            )
        for page_id in changed_page_ids:
            self._materialize_page(self.get_page(page_id))
        if changed_page_ids:
            self._materialize_indexes()

    def _seed_entity_types(self, connection: sqlite3.Connection) -> None:
        if connection.execute(
            "SELECT 1 FROM meta WHERE key='entity_types_seeded'"
        ).fetchone():
            return
        now = utc_now()
        # Existing databases were seeded before this marker existed. Only a
        # truly empty database receives defaults; otherwise a user's deletion
        # would be undone on the next request.
        if connection.execute("SELECT COUNT(*) FROM entity_types").fetchone()[0]:
            connection.execute(
                "INSERT OR REPLACE INTO meta(key,value) VALUES('entity_types_seeded', ?)",
                (now,),
            )
            return
        for type_id, display_name in DEFAULT_ENTITY_TYPES.items():
            connection.execute(
                "INSERT OR IGNORE INTO entity_types("
                "type_id, display_name, created_at, updated_at) VALUES(?,?,?,?)",
                (type_id, display_name, now, now),
            )
        connection.execute(
            "INSERT OR REPLACE INTO meta(key,value) VALUES('entity_types_seeded', ?)",
            (now,),
        )

    def _retire_legacy_entity_types(self, connection: sqlite3.Connection) -> None:
        marker = "entity_types_seven_defaults"
        if connection.execute("SELECT 1 FROM meta WHERE key=?", (marker,)).fetchone():
            return
        connection.execute("BEGIN IMMEDIATE")
        if not connection.execute("SELECT 1 FROM meta WHERE key=?", (marker,)).fetchone():
            now = utc_now()
            connection.execute(
                "INSERT OR IGNORE INTO entity_types(type_id,display_name,created_at,updated_at) VALUES(?,?,?,?)",
                (DEFAULT_ENTITY_TYPE, DEFAULT_ENTITY_TYPES[DEFAULT_ENTITY_TYPE], now, now),
            )
            # Leave workspace-owned rules and existing pages under their original
            # types, including archived pages. Do not silently change share scopes.
            retired = []
            for type_id in LEGACY_DEFAULT_ENTITY_TYPES:
                deleted = connection.execute(
                    "DELETE FROM entity_types WHERE type_id=? AND status='approved' AND schema_json='{}' "
                    "AND NOT EXISTS (SELECT 1 FROM pages WHERE page_type=?)",
                    (type_id, type_id),
                )
                if deleted.rowcount:
                    retired.append(type_id)
            connection.execute("INSERT INTO meta(key,value) VALUES(?,?)", (marker, _json(retired)))
        connection.commit()

    def _row_page(self, row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        payload = dict(row)
        payload["aliases"] = _loads(payload.pop("aliases_json", "[]"), [])
        payload["source_doc_ids"] = _loads(payload.pop("source_doc_ids_json", "[]"), [])
        payload["evidence_ids"] = _loads(payload.pop("evidence_ids_json", "[]"), [])
        return payload

    def _row_claim(self, row: sqlite3.Row) -> dict[str, Any]:
        payload = dict(row)
        payload["scope"] = _loads(payload.pop("scope_json", "{}"), {})
        payload["evidence_ids"] = _loads(payload.pop("evidence_ids_json", "[]"), [])
        return payload

    def _evidence_links_for_claims(
        self,
        connection: sqlite3.Connection,
        claim_ids: list[str],
    ) -> dict[str, list[dict[str, Any]]]:
        if not claim_ids:
            return {}
        result: dict[str, list[dict[str, Any]]] = {}
        for offset in range(0, len(claim_ids), 500):
            batch = claim_ids[offset : offset + 500]
            placeholders = ",".join("?" for _ in batch)
            rows = connection.execute(
                f"SELECT * FROM claim_evidence WHERE claim_id IN ({placeholders}) "
                "ORDER BY claim_id,evidence_id",
                batch,
            ).fetchall()
            for row in rows:
                payload = dict(row)
                result.setdefault(str(payload["claim_id"]), []).append(payload)
        return result

    def _claims_for(self, connection: sqlite3.Connection, page_id: str) -> list[dict[str, Any]]:
        rows = connection.execute(
            "SELECT * FROM claims WHERE page_id=? ORDER BY position, created_at",
            (page_id,),
        ).fetchall()
        claims = [self._row_claim(row) for row in rows]
        links_by_claim = self._evidence_links_for_claims(
            connection,
            [str(claim["claim_id"]) for claim in claims],
        )
        for claim in claims:
            links = links_by_claim.get(str(claim["claim_id"]), [])
            if not links:
                links = [
                    {
                        "claim_id": claim["claim_id"],
                        "evidence_id": evidence_id,
                        "relation": "supports",
                        "support_strength": 1.0,
                        "note": "",
                        "source_hash": "",
                        "verified_at": "",
                    }
                    for evidence_id in claim.get("evidence_ids") or []
                ]
            claim["evidence_links"] = links
        return claims

    def _page_in_connection(
        self,
        connection: sqlite3.Connection,
        page_id: str,
        *,
        include_claims: bool = True,
    ) -> dict[str, Any] | None:
        page = self._row_page(connection.execute("SELECT * FROM pages WHERE page_id=?", (page_id,)).fetchone())
        if page is not None and include_claims:
            page["claims"] = self._claims_for(connection, page_id)
        return page

    def _normalize_claims(self, claims: Any, *, page_id: str, now: str) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        if not isinstance(claims, list):
            return result
        if len(claims) > 500:
            raise WikiValidationError("Wiki page cannot contain more than 500 claims")
        seen_claim_ids: set[str] = set()
        for position, raw in enumerate(claims):
            if not isinstance(raw, dict):
                continue
            statement = str(raw.get("statement") or raw.get("value") or "").strip()
            if not statement:
                continue
            support_status = str(raw.get("support_status") or "manual_unverified").strip()
            if support_status not in ALLOWED_SUPPORT_STATUS:
                support_status = "manual_unverified"
            try:
                confidence = max(0.0, min(1.0, float(raw.get("confidence") or 0)))
            except Exception:
                confidence = 0.0
            claim_id = str(raw.get("claim_id") or f"claim-{uuid.uuid4().hex[:12]}")
            if not SAFE_ID_RE.fullmatch(claim_id):
                raise WikiValidationError(f"invalid Wiki claim_id: {claim_id}")
            if claim_id in seen_claim_ids:
                raise WikiValidationError(f"duplicate Wiki claim_id: {claim_id}")
            seen_claim_ids.add(claim_id)
            evidence_ids = _strings(raw.get("evidence_ids"))
            has_explicit_ids = "evidence_ids" in raw
            evidence_links: list[dict[str, Any]] = []
            seen_evidence_ids: set[str] = set()
            for link in raw.get("evidence_links") or []:
                if not isinstance(link, dict):
                    continue
                evidence_id = str(link.get("evidence_id") or "").strip()
                if not evidence_id or not SAFE_ID_RE.fullmatch(evidence_id):
                    continue
                if has_explicit_ids and evidence_id not in evidence_ids:
                    continue
                if evidence_id in seen_evidence_ids:
                    continue
                relation = str(link.get("relation") or "supports").strip()
                if relation not in ALLOWED_EVIDENCE_RELATIONS:
                    relation = "supports"
                try:
                    strength = max(0.0, min(1.0, float(link.get("support_strength", 1.0))))
                except Exception:
                    strength = 1.0
                evidence_links.append(
                    {
                        "claim_id": claim_id,
                        "evidence_id": evidence_id,
                        "relation": relation,
                        "support_strength": strength,
                        "note": str(link.get("note") or "").strip()[:2000],
                        "source_hash": str(link.get("source_hash") or "").strip(),
                        "source_version": str(link.get("source_version") or "").strip(),
                        "verified_at": str(link.get("verified_at") or "").strip(),
                    }
                )
                seen_evidence_ids.add(evidence_id)
                if evidence_id not in evidence_ids:
                    evidence_ids.append(evidence_id)
            for evidence_id in evidence_ids:
                if evidence_id in seen_evidence_ids or not SAFE_ID_RE.fullmatch(evidence_id):
                    continue
                evidence_links.append(
                    {
                        "claim_id": claim_id,
                        "evidence_id": evidence_id,
                        "relation": "supports",
                        "support_strength": 1.0,
                        "note": "",
                        "source_hash": "",
                        "verified_at": "",
                    }
                )
                seen_evidence_ids.add(evidence_id)
            result.append(
                {
                    "claim_id": claim_id,
                    "page_id": page_id,
                    "statement": statement,
                    "scope": dict(raw.get("scope") or {}) if isinstance(raw.get("scope"), dict) else {},
                    "evidence_ids": [link["evidence_id"] for link in evidence_links],
                    "evidence_links": evidence_links,
                    "support_status": support_status,
                    "confidence": confidence,
                    "origin": str(raw.get("origin") or "user").strip() or "user",
                    "position": position,
                    "created_at": str(raw.get("created_at") or now),
                    "updated_at": now,
                }
            )
        return result

    def _default_content(self, summary: str, claims: list[dict[str, Any]]) -> str:
        lines: list[str] = []
        if summary:
            lines.extend([summary.strip(), ""])
        claims = [
            claim for claim in claims
            if (claim.get("scope") or {}).get("source_kind") != "model_knowledge"
            and not (claim.get("origin") == "configured_entity_extraction"
                     and (claim.get("scope") or {}).get("schema") == measurements.SCHEMA)
        ]
        if claims:
            lines.extend(["## 综合结论", ""])
            for claim in claims:
                lines.append(f"- {claim['statement']}")
        return "\n".join(lines).strip()

    def _snapshot_evidence_links(self, claims: list[dict[str, Any]], *, now: str) -> None:
        """Capture evidence hashes so Wiki lint can detect later source drift."""

        evidence_ids = [
            str(link.get("evidence_id") or "")
            for claim in claims
            for link in claim.get("evidence_links") or []
            if str(link.get("evidence_id") or "")
        ]
        if not evidence_ids:
            return
        try:
            from tcode_agent.evidence import EvidenceStore
        except ImportError:
            return
        records = EvidenceStore.get_many(evidence_ids, workdir=self.workdir.as_posix())
        for claim in claims:
            for link in claim.get("evidence_links") or []:
                record = records.get(str(link.get("evidence_id") or ""))
                if record is None or link.get("source_hash"):
                    continue
                link["source_hash"] = record.content_hash
                link["source_version"] = record.source_version
                link["verified_at"] = now

    def _sync_fts(self, connection: sqlite3.Connection, page: dict[str, Any]) -> None:
        if not self._fts_available:
            return
        try:
            claims = self._claims_for(connection, str(page["page_id"]))
            content = "\n".join(
                [str(page.get("content") or ""), *[str(item.get("statement") or "") for item in claims]]
            )
            connection.execute("DELETE FROM page_fts WHERE page_id=?", (page["page_id"],))
            connection.execute(
                "INSERT INTO page_fts(page_id,title,aliases,summary,content) VALUES(?,?,?,?,?)",
                (
                    page["page_id"],
                    page["title"],
                    " ".join(page.get("aliases") or []),
                    page.get("summary") or "",
                    content,
                ),
            )
        except sqlite3.DatabaseError:
            self._fts_available = False

    def _mark_vector_dirty(self, connection: sqlite3.Connection) -> None:
        if not self.vector_search_enabled:
            return
        row = connection.execute(
            "SELECT value FROM meta WHERE key='vector_index_generation'"
        ).fetchone()
        try:
            generation = int(row["value"] if row is not None else 0) + 1
        except Exception:
            generation = 1
        connection.execute(
            "INSERT OR REPLACE INTO meta(key,value) VALUES('vector_index_dirty','1')"
        )
        connection.execute(
            "INSERT OR REPLACE INTO meta(key,value) VALUES('vector_index_generation',?)",
            (str(generation),),
        )

    def _mark_vector_clean_if_generation(self, expected_generation: int) -> bool:
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT value FROM meta WHERE key='vector_index_generation'"
            ).fetchone()
            try:
                current_generation = int(row["value"] if row is not None else 0)
            except Exception:
                current_generation = -1
            if current_generation != int(expected_generation):
                return False
            connection.execute(
                "INSERT OR REPLACE INTO meta(key,value) VALUES('vector_index_dirty','0')"
            )
            return True

    def _event(
        self,
        connection: sqlite3.Connection,
        event_type: str,
        actor: str,
        *,
        page_id: str = "",
        proposal_id: str = "",
        payload: dict[str, Any] | None = None,
    ) -> str:
        event_id = f"event-{uuid.uuid4().hex}"
        connection.execute(
            "INSERT INTO events(event_id,event_type,actor,page_id,proposal_id,payload_json,created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (
                event_id,
                event_type,
                actor,
                page_id or None,
                proposal_id or None,
                _json(payload or {}),
                utc_now(),
            ),
        )
        return event_id

    def _write_page_in_connection(
        self,
        connection: sqlite3.Connection,
        payload: dict[str, Any],
        *,
        actor: str,
        reason: str,
        origin: str,
        expected_revision: int | None = None,
    ) -> str:
        requested_id = str(payload.get("page_id") or "").strip()
        if requested_id and not SAFE_ID_RE.fullmatch(requested_id):
            raise WikiValidationError(f"invalid Wiki page_id: {requested_id}")
        requested_type = str(payload.get("page_type") or "").strip()
        page_type = requested_type or DEFAULT_ENTITY_TYPE
        if not ENTITY_TYPE_ID_RE.fullmatch(page_type):
            raise WikiValidationError("实体类型 ID 只能包含字母、数字、下划线、连字符或中文，且须以字母或中文开头")
        title = str(payload.get("title") or "").strip()
        if not title and requested_id:
            existing_by_id = self._page_in_connection(connection, requested_id)
            title = str((existing_by_id or {}).get("title") or "").strip()
            page_type = str((existing_by_id or {}).get("page_type") or page_type)
        if not title:
            raise WikiValidationError("Wiki page title is required")
        if len(title) > 500:
            raise WikiValidationError("Wiki page title cannot exceed 500 characters")
        slug = _slug(payload.get("slug") or title, requested_id or "page")
        requested_canonical_key = str(payload.get("canonical_key") or "").strip()
        canonical_key = requested_canonical_key or f"{page_type}:{slug}"
        row = None
        if requested_id:
            row = connection.execute("SELECT * FROM pages WHERE page_id=?", (requested_id,)).fetchone()
        if row is None:
            row = connection.execute("SELECT * FROM pages WHERE canonical_key=?", (canonical_key,)).fetchone()
        existing = self._row_page(row)
        if existing is not None and not requested_type:
            page_type = existing["page_type"]
        entity_type = connection.execute("SELECT status FROM entity_types WHERE type_id=?", (page_type,)).fetchone()
        if (existing is None or existing["page_type"] != page_type) and (entity_type is None or entity_type["status"] != "approved"):
            raise WikiValidationError("新页面的实体类型必须先在实体类型管理中申请并批准")
        if existing is not None and not requested_canonical_key:
            canonical_key = str(existing["canonical_key"])
        page_id = str((existing or {}).get("page_id") or requested_id or f"wiki-{uuid.uuid4().hex[:16]}")
        canonical_owner = connection.execute(
            "SELECT page_id FROM pages WHERE canonical_key=?",
            (canonical_key,),
        ).fetchone()
        if canonical_owner is not None and str(canonical_owner["page_id"]) != page_id:
            raise WikiConflictError(f"Wiki canonical_key already exists: {canonical_key}")
        current_revision = int((existing or {}).get("revision") or 0)
        if expected_revision is not None and current_revision != int(expected_revision):
            raise WikiConflictError(
                f"page revision conflict: expected {expected_revision}, current {current_revision}"
            )
        now = utc_now()
        existing_claims = self._claims_for(connection, page_id) if existing else []
        claims = (
            self._normalize_claims(payload.get("claims"), page_id=page_id, now=now)
            if "claims" in payload
            else existing_claims
        )
        self._snapshot_evidence_links(claims, now=now)
        for claim in claims:
            owner = connection.execute(
                "SELECT page_id FROM claims WHERE claim_id=?",
                (claim["claim_id"],),
            ).fetchone()
            if owner is not None and str(owner["page_id"]) != page_id:
                claim["claim_id"] = (
                    "claim-"
                    + hashlib.sha256(
                        f"{page_id}:{claim['claim_id']}".encode("utf-8")
                    ).hexdigest()[:24]
                )
                for link in claim.get("evidence_links") or []:
                    link["claim_id"] = claim["claim_id"]
        if origin == "user" and "claims" in payload:
            previous_claims = {item["claim_id"]: item for item in existing_claims}
            for claim in claims:
                previous = previous_claims.get(claim["claim_id"])
                meaningful = {
                    "statement": claim["statement"],
                    "scope": claim["scope"],
                    "evidence_ids": claim["evidence_ids"],
                    "evidence_links": claim["evidence_links"],
                    "support_status": claim["support_status"],
                    "confidence": claim["confidence"],
                }
                previous_meaningful = (
                    {
                        "statement": previous["statement"],
                        "scope": previous["scope"],
                        "evidence_ids": previous["evidence_ids"],
                        "evidence_links": previous.get("evidence_links") or [],
                        "support_status": previous["support_status"],
                        "confidence": previous["confidence"],
                    }
                    if previous
                    else None
                )
                if meaningful != previous_meaningful:
                    claim["origin"] = "user_note"
                    claim["support_status"] = "manual_unverified"
        summary = str(payload.get("summary", (existing or {}).get("summary") or "")).strip()
        content = str(payload.get("content", (existing or {}).get("content") or "")).strip()
        if len(summary) > 20_000:
            raise WikiValidationError("Wiki page summary cannot exceed 20000 characters")
        if len(content) > 2_000_000:
            raise WikiValidationError("Wiki page content cannot exceed 2000000 characters")
        if not content:
            content = self._default_content(summary, claims)
        aliases = _strings(payload.get("aliases", (existing or {}).get("aliases") or []))
        source_doc_ids = _strings(
            payload.get("source_doc_ids", (existing or {}).get("source_doc_ids") or [])
        )
        evidence_ids = _strings(
            payload.get("evidence_ids", (existing or {}).get("evidence_ids") or [])
        )
        for claim in claims:
            for evidence_id in claim.get("evidence_ids", []):
                if evidence_id not in evidence_ids:
                    evidence_ids.append(evidence_id)
        status = str(payload.get("status", (existing or {}).get("status") or "canonical")).strip()
        if status not in ALLOWED_PAGE_STATUS:
            raise WikiValidationError(f"unsupported Wiki page status: {status}")
        revision = current_revision + 1
        markdown_path = str((existing or {}).get("markdown_path") or "").strip()
        if not markdown_path:
            markdown_file = self.pages_root / page_type / f"{slug}--{page_id[-8:]}.md"
            try:
                markdown_path = markdown_file.relative_to(self.workdir).as_posix()
            except ValueError:
                markdown_path = markdown_file.as_posix()
        created_at = str((existing or {}).get("created_at") or now)
        created_by = str((existing or {}).get("created_by") or actor)
        archived_at = now if status == "archived" else None
        if existing and existing["status"] == "archived" and not archived_at:
            connection.execute("DELETE FROM meta WHERE key=?", ("merged:" + canonical_key,))
        fingerprint = _digest(
            {
                "page_type": page_type,
                "title": title,
                "summary": summary,
                "content": content,
                "status": status,
                "aliases": aliases,
                "source_doc_ids": source_doc_ids,
                "evidence_ids": evidence_ids,
                "claims": claims,
            }
        )
        connection.execute(
            """
            INSERT INTO pages(
                page_id,canonical_key,page_type,title,slug,summary,content,status,revision,
                content_hash,aliases_json,source_doc_ids_json,evidence_ids_json,origin,
                created_by,updated_by,markdown_path,created_at,updated_at,archived_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(page_id) DO UPDATE SET
                canonical_key=excluded.canonical_key,page_type=excluded.page_type,
                title=excluded.title,slug=excluded.slug,summary=excluded.summary,
                content=excluded.content,status=excluded.status,revision=excluded.revision,
                content_hash=excluded.content_hash,aliases_json=excluded.aliases_json,
                source_doc_ids_json=excluded.source_doc_ids_json,
                evidence_ids_json=excluded.evidence_ids_json,origin=excluded.origin,
                updated_by=excluded.updated_by,markdown_path=excluded.markdown_path,
                updated_at=excluded.updated_at,archived_at=excluded.archived_at
            """,
            (
                page_id,
                canonical_key,
                page_type,
                title,
                slug,
                summary,
                content,
                status,
                revision,
                fingerprint,
                _json(aliases),
                _json(source_doc_ids),
                _json(evidence_ids),
                origin,
                created_by,
                actor,
                markdown_path,
                created_at,
                now,
                archived_at,
            ),
        )
        connection.execute("DELETE FROM claims WHERE page_id=?", (page_id,))
        for claim in claims:
            connection.execute(
                "INSERT INTO claims(claim_id,page_id,statement,scope_json,evidence_ids_json,"
                "support_status,confidence,origin,position,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    claim["claim_id"],
                    page_id,
                    claim["statement"],
                    _json(claim["scope"]),
                    _json(claim["evidence_ids"]),
                    claim["support_status"],
                    claim["confidence"],
                    claim["origin"],
                    claim["position"],
                    claim["created_at"],
                    claim["updated_at"],
                ),
            )
            for link in claim.get("evidence_links") or []:
                connection.execute(
                    "INSERT INTO claim_evidence("
                    "claim_id,evidence_id,relation,support_strength,note,source_hash,verified_at,source_version) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (
                        claim["claim_id"],
                        link["evidence_id"],
                        link["relation"],
                        link["support_strength"],
                        link["note"],
                        link["source_hash"],
                        link["verified_at"],
                        link.get("source_version", ""),
                    ),
                )
        connection.execute("DELETE FROM dependencies WHERE page_id=?", (page_id,))
        for dependency_type, values in (("paper", source_doc_ids), ("evidence", evidence_ids)):
            for dependency_id in values:
                connection.execute(
                    "INSERT INTO dependencies(page_id,dependency_type,dependency_id,created_at) "
                    "VALUES(?,?,?,?)",
                    (page_id, dependency_type, dependency_id, now),
                )
        page = self._page_in_connection(connection, page_id) or {}
        snapshot = dict(page)
        revision_id = f"revision-{uuid.uuid4().hex}"
        connection.execute(
            "INSERT INTO revisions(revision_id,page_id,revision,parent_revision,snapshot_json,"
            "actor,reason,origin,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                revision_id,
                page_id,
                revision,
                current_revision or None,
                _json(snapshot),
                actor,
                reason,
                origin,
                now,
            ),
        )
        def claim_facts(items):
            return [
                {k: c.get(k) for k in ("statement","scope","evidence_ids","support_status","confidence")}
                for c in items
            ]

        changed = (not existing or any(existing.get(k) != page.get(k) for k in
                   ("content","status","evidence_ids","source_doc_ids")) or
                   claim_facts(existing_claims) != claim_facts(page.get("claims") or []))
        self._event(
            connection,
            "page_created" if current_revision == 0 else "page_updated",
            actor,
            page_id=page_id,
            payload={"material_changed": changed, "revision": revision, "reason": reason, "origin": origin},
        )
        self._sync_fts(connection, page)
        self._mark_vector_dirty(connection)
        if changed:
            connection._history_change = "knowledge" if status == "canonical" else "invalidation"
        return page_id

    def _entity_link_candidates(self, connection, content, *, page_id="", drafts=(), query=""):
        targets = {}
        pages = [
            (row["page_id"], row["title"], row["page_type"], _loads(row["aliases_json"], []))
            for row in connection.execute(
                "SELECT page_id,title,page_type,aliases_json FROM pages WHERE status!='archived' AND page_id!=?",
                (page_id,),
            )
        ]
        pages.extend(drafts)
        for target, title, page_type, aliases in pages:
            entry = {"page_id": target, "title": title, "page_type": page_type}
            for name in set([title, *aliases]):
                if name:
                    matches = targets.setdefault(name.casefold(), [])
                    if entry not in matches:
                        matches.append(entry)
        found = mentions(content, [query] if query else targets, exact=bool(query))
        for mention in found:
            mention["targets"] = targets.get(mention["label"].casefold(), [])[:20]
        return found

    def _attach_link_candidates(self, connection, operations, *, trigger_kind="", limit=20):
        """Attach review-only link hints; never insert or preselect a link here."""
        if trigger_kind not in {
            "paper_ingest", "paper_extraction", "glycoall_import", "conversation_correction",
            "llm_regeneration", "external_harness",
        }:
            return
        for index, operation in enumerate(operations[:40]):
            page = operation.get("page") or {}
            content = str(page.get("content") or "")
            if not content or len(content) > 200_000:
                continue
            drafts = [
                (f"@{other_index}", target["title"], target.get("page_type", DEFAULT_ENTITY_TYPE), target.get("aliases") or [])
                for other_index, other in enumerate(operations)
                if other_index != index and (target := other.get("page"))
                and not target.get("page_id") and target.get("title")
            ]
            candidates = self._entity_link_candidates(
                connection, content, page_id=page.get("page_id", ""), drafts=drafts,
            )
            seen = set()
            suggestions = []
            for mention in candidates:
                label = str(mention.get("label") or "").strip()
                targets = mention.get("targets") or []
                # Short labels such as WT are too ambiguous for an automatic hint.
                if len(label) < 3 or not targets:
                    continue
                identity = (label.casefold(), int(mention.get("start") or 0))
                if identity in seen:
                    continue
                seen.add(identity)
                suggestions.append({
                    "start": mention["start"], "label": mention["label"],
                    "excerpt": mention["excerpt"][:240], "targets": targets[:20],
                })
                if len(suggestions) >= limit:
                    break
            if suggestions:
                operation["link_candidates"] = suggestions

    def entity_link_options(self, *, page_id="", proposal_id="", operation_index=0, query=""):
        with closing(self._connect()) as connection:
            if not proposal_id:
                page = self._page_in_connection(connection, page_id)
                if not page:
                    raise WikiNotFoundError("Wiki 页面不存在")
                return {
                    "revision": page["revision"],
                    "mentions": self._entity_link_candidates(
                        connection, page["content"], page_id=page_id, query=query,
                    ),
                }
            proposal = self._row_proposal(connection.execute(
                "SELECT * FROM proposals WHERE proposal_id=?", (proposal_id,)
            ).fetchone())
            if not proposal or proposal["status"] != "pending_review":
                raise WikiNotFoundError("待审核 Proposal 不存在")
            operations = proposal["operations"]
            if not 0 <= operation_index < len(operations):
                raise WikiValidationError("Proposal 操作编号无效")
            page = operations[operation_index].get("page") or {}
            drafts = [
                (f"@{index}", target["title"], target.get("page_type", DEFAULT_ENTITY_TYPE), target.get("aliases") or [])
                for index, operation in enumerate(operations)
                if index != operation_index and (target := operation.get("page"))
                and not target.get("page_id") and target.get("title")
            ]
            content = page.get("content") or ""
            if proposal["trigger_kind"] == "topic_synthesis":
                content = self._default_content("", page.get("claims") or [])
            return {
                "proposal_hash": proposal["proposal_hash"],
                "mentions": self._entity_link_candidates(
                    connection, content, page_id=page.get("page_id", ""), drafts=drafts, query=query,
                ),
            }

    def _insert_entity_links(self, connection, content, choices, *, source_id="", drafts=None):
        if not isinstance(choices, list) or len(choices) > 50:
            raise WikiValidationError("每次最多确认 50 条实体链接")
        validated = []
        for item in choices:
            if (not isinstance(item, dict) or type(item.get("start")) is not int
                    or not isinstance(item.get("label"), str) or not 0 < len(item["label"]) <= 500
                    or not isinstance(item.get("page_id"), str)):
                raise WikiValidationError("实体链接选择无效")
            target = item["page_id"]
            if drafts is not None and target.startswith("@"):
                target = drafts.get(target)
                if target is None:
                    continue
            elif not SAFE_ID_RE.fullmatch(target) or connection.execute(
                "SELECT 1 FROM pages WHERE page_id=? AND status!='archived'", (target,)
            ).fetchone() is None:
                raise WikiConflictError("目标 Wiki 页面不可用，请重新选择")
            if target == source_id:
                raise WikiValidationError("请选择其他 Wiki 页面")
            validated.append({**item, "page_id": target})
        try:
            return insert_links(content, validated)
        except ValueError as exc:
            raise WikiConflictError(str(exc)) from exc

    def add_entity_links(self, page_id, *, actor, expected_revision, choices):
        with self._transaction() as connection:
            page = self._page_in_connection(connection, page_id)
            if not page:
                raise WikiNotFoundError("Wiki 页面不存在")
            if page["revision"] != expected_revision:
                raise WikiConflictError("Wiki 正文已更新，请重新选择链接")
            content = self._insert_entity_links(connection, page["content"], choices, source_id=page_id)
            if content != page["content"]:
                self._write_page_in_connection(
                    connection, {"page_id": page_id, "content": content}, actor=actor,
                    reason="entity_links", origin=page["origin"], expected_revision=expected_revision,
                )
        updated = self.get_page(page_id, include_history=True)
        self._materialize_page(updated)
        self._materialize_indexes()
        return updated

    def save_page(
        self,
        payload: dict[str, Any],
        *,
        actor: str,
        reason: str = "user_edit",
        origin: str = "user",
        expected_revision: int | None = None,
        refresh_indexes: bool = True,
    ) -> dict[str, Any]:
        with self._transaction() as connection:
            page_id = self._write_page_in_connection(
                connection,
                dict(payload or {}),
                actor=actor,
                reason=reason,
                origin=origin,
                expected_revision=expected_revision,
            )
        page = self.get_page(page_id)
        self._materialize_page(page)
        if refresh_indexes:
            self._materialize_indexes()
        return page

    def get_page(self, page_id: str, *, include_history: bool = False) -> dict[str, Any]:
        connection = self._connect()
        try:
            page = self._page_in_connection(connection, str(page_id or "").strip())
            if page is None:
                raise WikiNotFoundError(f"Wiki page not found: {page_id}")
            if include_history:
                rows = connection.execute(
                    "SELECT revision_id,revision,parent_revision,actor,reason,origin,created_at "
                    "FROM revisions WHERE page_id=? ORDER BY revision DESC LIMIT 100",
                    (page_id,),
                ).fetchall()
                page["history"] = [dict(row) for row in rows]
            return page
        finally:
            connection.close()

    def live_claims(self, claims):
        return provenance.annotate(claims, self.workdir)

    def published_topic_page_id(self, research_id: str) -> str | None:
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT page_id FROM pages WHERE canonical_key=? AND status='canonical'",
                (f"research-topic:{research_id}",),
            ).fetchone()
            return row["page_id"] if row else None
        finally:
            connection.close()

    def get_page_user_notes(self, page_id: str) -> dict[str, Any]:
        normalized_page_id = str(page_id or "").strip()
        connection = self._connect()
        try:
            if connection.execute(
                "SELECT 1 FROM pages WHERE page_id=?",
                (normalized_page_id,),
            ).fetchone() is None:
                raise WikiNotFoundError(f"Wiki page not found: {page_id}")
            row = connection.execute(
                "SELECT content,revision,updated_by,updated_at "
                "FROM page_user_notes WHERE page_id=?",
                (normalized_page_id,),
            ).fetchone()
            return {
                "page_id": normalized_page_id,
                "user_notes": str(row["content"] or "") if row is not None else "",
                "user_notes_revision": int(row["revision"] or 0) if row is not None else 0,
                "user_notes_updated_by": str(row["updated_by"] or "") if row is not None else "",
                "user_notes_updated_at": str(row["updated_at"] or "") if row is not None else "",
            }
        finally:
            connection.close()

    def save_page_user_notes(
        self,
        page_id: str,
        content: str,
        *,
        actor: str,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        normalized_page_id = str(page_id or "").strip()
        notes = str(content or "")
        if len(notes) > 500_000:
            raise WikiValidationError("Wiki user notes cannot exceed 500000 characters")
        with self._transaction() as connection:
            if connection.execute(
                "SELECT 1 FROM pages WHERE page_id=?",
                (normalized_page_id,),
            ).fetchone() is None:
                raise WikiNotFoundError(f"Wiki page not found: {page_id}")
            row = connection.execute(
                "SELECT revision FROM page_user_notes WHERE page_id=?",
                (normalized_page_id,),
            ).fetchone()
            current_revision = int(row["revision"] or 0) if row is not None else 0
            if expected_revision is not None and current_revision != int(expected_revision):
                raise WikiConflictError(
                    "user notes revision conflict: "
                    f"expected {expected_revision}, current {current_revision}"
                )
            revision = current_revision + 1
            now = utc_now()
            connection.execute(
                "INSERT INTO page_user_notes(page_id,content,revision,updated_by,updated_at) "
                "VALUES(?,?,?,?,?) ON CONFLICT(page_id) DO UPDATE SET "
                "content=excluded.content,revision=excluded.revision,"
                "updated_by=excluded.updated_by,updated_at=excluded.updated_at",
                (normalized_page_id, notes, revision, str(actor or ""), now),
            )
            self._event(
                connection,
                "page_user_notes_updated",
                str(actor or ""),
                page_id=normalized_page_id,
                payload={"notes_revision": revision},
            )
        return self.get_page_user_notes(normalized_page_id)

    def list_pages(
        self,
        *,
        status: str = "",
        page_type: str = "",
        include_archived: bool = False,
        limit: int = 50,
        offset: int = 0,
        allowed_page_ids: Iterable[str] | None = None,
        allowed_page_types: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        conditions: list[str] = []
        values: list[Any] = []
        if status:
            conditions.append("status=?")
            values.append(status)
        elif not include_archived:
            conditions.append("status!='archived'")
        if page_type:
            conditions.append("page_type=?")
            values.append(page_type)
        scope_condition, scope_values = self._page_scope_condition(
            allowed_page_ids,
            allowed_page_types,
        )
        if scope_condition:
            conditions.append(scope_condition)
            values.extend(scope_values)
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        safe_limit = max(1, min(200, int(limit)))
        safe_offset = max(0, int(offset))
        connection = self._connect()
        try:
            total = int(connection.execute(f"SELECT COUNT(*) FROM pages{where}", values).fetchone()[0])
            rows = connection.execute(
                f"SELECT * FROM pages{where} ORDER BY updated_at DESC LIMIT ? OFFSET ?",
                [*values, safe_limit, safe_offset],
            ).fetchall()
            return {
                "total": total,
                "limit": safe_limit,
                "offset": safe_offset,
                "pages": [
                    {key: value for key, value in (self._row_page(row) or {}).items() if key != "content"}
                    for row in rows
                ],
            }
        finally:
            connection.close()

    @staticmethod
    def _page_scope_condition(
        allowed_page_ids: Iterable[str] | None,
        allowed_page_types: Iterable[str] | None,
        *,
        alias: str = "",
    ) -> tuple[str, list[str]]:
        if allowed_page_ids is None and allowed_page_types is None:
            return "", []
        page_ids = sorted({str(item).strip() for item in (allowed_page_ids or []) if str(item).strip()})
        page_types = sorted(
            {str(item).strip() for item in (allowed_page_types or []) if str(item).strip()}
        )
        prefix = f"{alias}." if alias else ""
        clauses: list[str] = []
        values: list[str] = []
        if page_ids:
            clauses.append(f"{prefix}page_id IN ({','.join('?' for _ in page_ids)})")
            values.extend(page_ids)
        if page_types:
            clauses.append(f"{prefix}page_type IN ({','.join('?' for _ in page_types)})")
            values.extend(page_types)
        return (f"({' OR '.join(clauses)})" if clauses else "0"), values

    def paper_measurements(
        self, page: dict[str, Any], *, allowed_page_ids=None, allowed_page_types=None,
    ) -> list[dict[str, Any]]:
        """Return published extraction measurements for a paper, protein or variant."""
        return self.article_measurements(
            page, allowed_page_ids=allowed_page_ids, allowed_page_types=allowed_page_types,
            schema="tcode.measurement/v1",
        )

    def article_measurements(
        self, page: dict[str, Any], *, allowed_page_ids=None, allowed_page_types=None, schema="",
    ) -> list[dict[str, Any]]:
        """Project measurement claims, or compiler facts when no schema is given."""
        page_scope, scope_args = self._page_scope_condition(
            allowed_page_ids, allowed_page_types, alias="p",
        )
        if schema:
            constraint = "json_extract(c.scope_json, '$.schema') = ?"
            constraint_args = [schema]
        else:
            constraint = (
                "(json_extract(c.scope_json, '$.schema') = 'tcode.measurement/v1' "
                "OR (json_extract(c.scope_json, '$.fact_type') IN ('kinetic_metric', 'assay_result') "
                "AND json_extract(c.scope_json, '$.table_alignment_status') = 'aligned' "
                "AND json_array_length(c.evidence_ids_json) > 0 AND c.page_id = ?))"
            )
            constraint_args = [page["page_id"]]
        constraints = ["p.status != 'archived'", constraint]
        args = list(constraint_args)
        if page_scope:
            constraints.append(page_scope)
            args.extend(scope_args)
        if page["page_type"] == "protein":
            constraints.append(
                "(c.page_id = ? OR json_extract(c.scope_json, '$.protein_key') = ? "
                "OR json_extract(c.scope_json, '$.entity.canonical_key') = ?)"
            )
            args.extend([page["page_id"], page["canonical_key"], page["canonical_key"]])
        elif page["page_type"] == "paper" and page.get("source_doc_ids"):
            docs = page["source_doc_ids"]
            constraints.append(f"(c.page_id = ? OR json_extract(c.scope_json, '$.source_doc_id') IN ({','.join('?' for _ in docs)}))")
            args.extend([page["page_id"], *docs])
        else:
            constraints.append("c.page_id = ?")
            args.append(page["page_id"])
        connection = self._connect()
        try:
            rows = connection.execute(
                "SELECT c.* FROM claims c JOIN pages p ON c.page_id = p.page_id "
                f"WHERE {' AND '.join(constraints)} ORDER BY c.page_id, c.position, c.claim_id LIMIT 1001",
                args,
            ).fetchall()
            if len(rows) > 1000:
                raise WikiValidationError("匹配的测量超过 1000 条，请查看单篇论文或变体。")
            claims = [self._row_claim(row) for row in rows]
            links = self._evidence_links_for_claims(connection, [c["claim_id"] for c in claims])
            for claim in claims:
                claim["evidence_links"] = links.get(claim["claim_id"], [])
            return claims
        finally:
            connection.close()

    def article_reading_links(self, page, *, allowed_page_ids=None, allowed_page_types=None):
        scope, args = self._page_scope_condition(allowed_page_ids, allowed_page_types)
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT page_id,title,page_type,aliases_json FROM pages WHERE status!='archived'"
                + (f" AND {scope}" if scope else ""), args,
            )
            return reading_links(page, (
                (row["page_id"], row["title"], row["page_type"], _loads(row["aliases_json"], []))
                for row in rows
            ))

    def article_related_pages(self, page, *, allowed_page_ids=None, allowed_page_types=None):
        """Find readable Wiki entries attached to the article's source papers."""
        docs = dict.fromkeys(page.get("source_doc_ids") or [])
        if not docs:
            return []
        scope, scope_args = self._page_scope_condition(allowed_page_ids, allowed_page_types, alias="p")
        page_filter = "p.page_type != 'paper'" if page["page_type"] == "paper" else "p.page_type = 'paper'"
        connection = self._connect()
        try:
            return [dict(row) for row in connection.execute(
                "SELECT p.page_id, p.title, p.page_type, d.dependency_id AS doc_id "
                "FROM dependencies d JOIN pages p ON p.page_id = d.page_id "
                "WHERE d.dependency_type = 'paper' AND p.status != 'archived' AND p.page_id != ? "
                f"AND {page_filter} "
                f"AND d.dependency_id IN ({','.join('?' for _ in docs)}) "
                + (f"AND {scope} " if scope else "")
                + "ORDER BY p.page_type, p.title, p.page_id, d.dependency_id",
                [page["page_id"], *docs, *scope_args],
            )]
        finally:
            connection.close()

    @staticmethod
    def _duplicate_terms(page):
        import unicodedata
        return {" ".join(unicodedata.normalize("NFKC", term).casefold().split())
                for term in [page["title"], *page["aliases"]] if term.strip()}

    def duplicate_entities(self, page):
        if page["page_type"] in {"paper", "reading"} or page["status"] == "archived":
            return []
        names = self._duplicate_terms(page)
        connection = self._connect()
        try:
            result = []
            for row in connection.execute(
                "SELECT page_id,title,summary,revision,aliases_json FROM pages "
                "WHERE page_type=? AND page_id!=? AND status!='archived' ORDER BY updated_at DESC",
                (page["page_type"], page["page_id"]),
            ):
                other = dict(row)
                other["aliases"] = _loads(other.pop("aliases_json"), [])
                common = names & self._duplicate_terms(other)
                if common:
                    result.append({**other, "matches": sorted(common), "summary": other["summary"][:240]})
                    if len(result) == 20:
                        break
            return result
        finally:
            connection.close()

    def merge_entities(self, target_id, source_id, *, actor, revisions, shared):
        touched = []
        with self._transaction() as conn:
            target = self._page_in_connection(conn, target_id)
            source = self._page_in_connection(conn, source_id)
            if (not target or not source or source_id == target_id or target["page_type"] in {"paper", "reading"}
                    or source["page_type"] != target["page_type"]
                    or not self._duplicate_terms(target).intersection(self._duplicate_terms(source))):
                raise WikiValidationError("只允许合并同类型、名称或别名重合的实体")
            for page in (target, source):
                if page["status"] == "archived" or revisions.get(page["page_id"]) != page["revision"]:
                    raise WikiConflictError("条目已变化，请重新核对")
                if shared(page):
                    raise WikiConflictError("请先撤销涉及这些条目的共享，再合并")
            old, new = source["canonical_key"], target["canonical_key"]
            for field in ("aliases", "source_doc_ids", "evidence_ids"):
                target[field] = _strings([*target[field], *source[field]])
            if source["title"] != target["title"] and source["title"] not in target["aliases"]:
                target["aliases"].append(source["title"])
            target["claims"].extend(source["claims"])
            if source["content"] and source["content"] != target["content"]:
                target["content"] += "\n\n## 合并资料\n\n" + source["content"]
            source["status"] = "archived"
            others = conn.execute(
                "SELECT page_id FROM pages WHERE status!='archived' AND page_id NOT IN (?,?) AND "
                "(instr(content,?) OR page_id IN (SELECT page_id FROM claims WHERE instr(scope_json,?)))",
                (source_id, target_id, "wiki:" + source_id, old),
            ).fetchall()
            for page in [source, target, *(self._page_in_connection(conn, row[0]) for row in others)]:
                if page is not source:
                    if page is not target and shared(page):
                        raise WikiConflictError("引用页正在共享，需先解除共享")
                    def redirect(match):
                        if match[2] != source_id:
                            return match[0]
                        return match[1] if page is target else f"[{match[1]}](wiki:{target_id})"
                    page["content"] = LINK.sub(redirect, page["content"])
                    for claim in page["claims"]:
                        scope = claim["scope"]
                        for field in ("target_canonical_key", "protein_key"):
                            if scope.get(field) == old:
                                scope[field] = new
                        entity = scope.get("entity")
                        if isinstance(entity, dict) and entity.get("canonical_key") == old:
                            entity.update(canonical_key=new, title=target["title"])
                touched.append(self._write_page_in_connection(
                    conn, page, actor=actor, reason=f"merge:{source_id}:{target_id}",
                    origin="entity_merge", expected_revision=page["revision"],
                ))
            conn.execute("UPDATE entity_relations SET target_page_id=? WHERE target_page_id=?", (target_id, source_id))
            self._sync_entity_relations(conn, {"trigger_kind": "paper_ingest"},
                                        [{"page": {**target, "_sync_relations": True}}])
            conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", ("merged:" + old, target_id))
            conn.execute("UPDATE meta SET value=? WHERE key LIKE 'merged:%' AND value=?", (target_id, source_id))
        for page_id in touched:
            self._materialize_page(self.get_page(page_id))
        self._materialize_indexes()
        return {"target_id": target_id, "archived_id": source_id, "references": len(others)}

    def document_entity_key(self, kind, name, doc_id, *, identifier="", legacy_keys=(), namespaces=None):
        key = entity_key(kind, name, doc_id=doc_id, identifier=identifier, namespaces=namespaces)
        connection = self._connect()
        try:
            for candidate in (key, *legacy_keys):
                redirect = connection.execute(
                    "SELECT p.canonical_key FROM meta m JOIN pages p ON p.page_id=m.value "
                    "WHERE m.key=? AND p.status!='archived' AND p.page_type=?", ("merged:" + candidate, kind),
                ).fetchone()
                if redirect and candidate == key:
                    return redirect[0]
                row = connection.execute(
                    "SELECT page_type,source_doc_ids_json FROM pages WHERE canonical_key=?", (candidate,),
                ).fetchone()
                if row is not None and row["page_type"] == kind:
                    docs = _loads(row["source_doc_ids_json"], [])
                    if candidate == key or docs == [doc_id]:
                        return candidate
            return key
        finally:
            connection.close()

    def search(
        self,
        query: str,
        *,
        limit: int = 8,
        status: str = "",
        page_type: str = "",
        include_archived: bool = False,
        allowed_page_ids: Iterable[str] | None = None,
        allowed_page_types: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        text = str(query or "").strip()
        normalized_status = str(status or "").strip()
        if not text:
            listed = self.list_pages(
                status=normalized_status,
                page_type=page_type,
                include_archived=include_archived,
                limit=limit,
                allowed_page_ids=allowed_page_ids,
                allowed_page_types=allowed_page_types,
            )
            return {
                "query": text,
                "hits": listed["pages"],
                "total": listed["total"],
                "search_mode": "recent",
                "vector": self.vector_status(),
            }
        safe_limit = max(1, min(50, int(limit)))
        candidate_limit = max(safe_limit, min(200, safe_limit * 4))
        connection = self._connect()
        try:
            rows: list[sqlite3.Row] = []
            tokens = [match.group(0) for match in TOKEN_RE.finditer(text)][:12]
            if self._fts_available and tokens:
                fts_query = " OR ".join(f'"{token.replace(chr(34), "")}"' for token in tokens)
                if normalized_status:
                    archived_clause = " AND p.status=?"
                    status_values = [normalized_status]
                else:
                    archived_clause = "" if include_archived else " AND p.status!='archived'"
                    status_values = []
                scope_condition, scope_values = self._page_scope_condition(
                    allowed_page_ids,
                    allowed_page_types,
                    alias="p",
                )
                scope_clause = f" AND {scope_condition}" if scope_condition else ""
                if page_type:
                    scope_clause += " AND p.page_type=?"
                    scope_values.append(page_type)
                try:
                    rows = connection.execute(
                        "SELECT p.*, bm25(page_fts) AS rank FROM page_fts "
                        "JOIN pages p ON p.page_id=page_fts.page_id "
                        f"WHERE page_fts MATCH ?{archived_clause}{scope_clause} ORDER BY rank LIMIT ?",
                        [fts_query, *status_values, *scope_values, candidate_limit],
                    ).fetchall()
                except sqlite3.DatabaseError:
                    rows = []
            if not rows:
                like = f"%{text}%"
                if normalized_status:
                    archived_clause = " AND status=?"
                    status_values = [normalized_status]
                else:
                    archived_clause = "" if include_archived else " AND status!='archived'"
                    status_values = []
                scope_condition, scope_values = self._page_scope_condition(
                    allowed_page_ids,
                    allowed_page_types,
                )
                scope_clause = f" AND {scope_condition}" if scope_condition else ""
                if page_type:
                    scope_clause += " AND page_type=?"
                    scope_values.append(page_type)
                rows = connection.execute(
                    "SELECT *, 0 AS rank FROM pages WHERE "
                    "(title LIKE ? OR summary LIKE ? OR content LIKE ? OR aliases_json LIKE ?)"
                    f"{archived_clause}{scope_clause} ORDER BY updated_at DESC LIMIT ?",
                    [like, like, like, like, *status_values, *scope_values, candidate_limit],
                ).fetchall()
            pages_by_id = {
                str(row["page_id"]): self._row_page(row) or {} for row in rows
            }
            lexical_scores = {
                str(row["page_id"]): 1.0 - (index / max(1, len(rows)))
                for index, row in enumerate(rows)
            }
            vector_status = self.vector_status()
            vector_scores: dict[str, float] = {}
            vector_chunks: dict[str, list[dict[str, Any]]] = {}
            vector_result: dict[str, Any] = {"status": "disabled", "hits": []}
            if (
                self.vector_search_enabled
                and vector_status["available"]
                and not vector_status["dirty"]
                and normalized_status != "archived"
            ):
                try:
                    vector_result = self.vector_index.search(text, limit=candidate_limit)
                    if vector_result.get("status") == "ready":
                        vector_scores = {
                            str(item["page_id"]): max(
                                0.0,
                                min(1.0, (float(item.get("score") or 0.0) + 1.0) / 2.0),
                            )
                            for item in vector_result.get("hits") or []
                        }
                        vector_chunks = {
                            str(item["page_id"]): [
                                dict(chunk)
                                for chunk in list(item.get("chunks") or [])[:3]
                                if isinstance(chunk, dict)
                            ]
                            for item in vector_result.get("hits") or []
                        }
                    elif vector_result.get("status") == "version_mismatch":
                        # 服务失联导致查询暂时降级哈希，不是已有模型索引损坏。
                        # 不因每次查询重复排队重建同一个健康索引。
                        if not str(vector_result.get("query_embedding_version") or "").startswith("hash-"):
                            self._mark_vector_dirty(connection)
                            vector_status["dirty"] = True
                except Exception as exc:
                    vector_result = {
                        "status": "error",
                        "hits": [],
                        "error_type": type(exc).__name__,
                    }
            missing_ids = [page_id for page_id in vector_scores if page_id not in pages_by_id]
            if missing_ids:
                placeholders = ",".join("?" for _ in missing_ids)
                if normalized_status:
                    archived_clause = " AND status=?"
                    status_values = [normalized_status]
                else:
                    archived_clause = "" if include_archived else " AND status!='archived'"
                    status_values = []
                scope_condition, scope_values = self._page_scope_condition(
                    allowed_page_ids,
                    allowed_page_types,
                )
                scope_clause = f" AND {scope_condition}" if scope_condition else ""
                if page_type:
                    scope_clause += " AND page_type=?"
                    scope_values.append(page_type)
                vector_rows = connection.execute(
                    f"SELECT * FROM pages WHERE page_id IN ({placeholders}){archived_clause}{scope_clause}",
                    [*missing_ids, *status_values, *scope_values],
                ).fetchall()
                for row in vector_rows:
                    pages_by_id[str(row["page_id"])] = self._row_page(row) or {}
            vector_scores = {
                page_id: score for page_id, score in vector_scores.items() if page_id in pages_by_id
            }

            ranked: list[tuple[str, float]] = []
            all_ids = set(lexical_scores) | set(vector_scores)
            for page_id in all_ids:
                lexical = lexical_scores.get(page_id, 0.0)
                vector = vector_scores.get(page_id, 0.0)
                if page_id in lexical_scores and page_id in vector_scores:
                    score = (1.0 - self.vector_search_weight) * lexical + self.vector_search_weight * vector
                elif page_id in vector_scores:
                    score = vector * self.vector_search_weight
                else:
                    score = lexical * (1.0 - self.vector_search_weight)
                ranked.append((page_id, score))
            ranked.sort(key=lambda item: item[1], reverse=True)
            hits: list[dict[str, Any]] = []
            lowered = text.casefold()
            for page_id, hybrid_score in ranked[:safe_limit]:
                page = dict(pages_by_id.get(page_id) or {})
                if not page:
                    continue
                body = page.pop("content", "") or ""
                claims = self._claims_for(connection, page_id)
                matched = [
                    claim
                    for claim in claims
                    if lowered in str(claim.get("statement") or "").casefold()
                    or any(token.casefold() in str(claim.get("statement") or "").casefold() for token in tokens)
                ][:8]
                page["matched_claims"] = matched
                page["lexical_score"] = lexical_scores.get(page_id, 0.0)
                page["vector_score"] = vector_scores.get(page_id, 0.0)
                page["score"] = hybrid_score
                page["matched_chunks"] = vector_chunks.get(page_id, [])
                if not page["matched_chunks"] and page_id in lexical_scores:
                    offset = 0
                    for number, raw in enumerate(body.splitlines(keepends=True), 1):
                        line = raw.rstrip("\r\n")
                        if lowered in line.casefold() and len(line) <= 1200:
                            page["matched_chunks"].append({
                                "chunk_id": f"{page_id}:line:{number}", "content": line,
                                "line_start": number, "line_end": number, "byte_start": offset,
                                "byte_end": offset + len(line.encode()), "score": lexical_scores[page_id],
                            })
                            if len(page["matched_chunks"]) == 3:
                                break
                        offset += len(raw.encode())
                hits.append(page)
            used_vector = bool(vector_scores)
            return {
                "query": text,
                "hits": hits,
                "total": len(hits),
                "search_mode": "hybrid" if used_vector else "fts",
                "vector": {
                    **vector_status,
                    "query_status": vector_result.get("status"),
                },
            }
        finally:
            connection.close()

    def archive_page(
        self, page_id: str, *, actor: str, expected_revision: int | None = None, refresh_indexes: bool = True,
    ) -> dict[str, Any]:
        page = self.get_page(page_id)
        page["status"] = "archived"
        updated = self.save_page(
            page,
            actor=actor,
            reason="soft_delete",
            origin="user",
            expected_revision=expected_revision,
            refresh_indexes=refresh_indexes,
        )
        _atomic_write(
            self.archive_root / f"{page_id}.json",
            _pretty_json(
                {
                    "page_id": page_id,
                    "archived_at": updated.get("archived_at"),
                    "archived_by": actor,
                    "revision": updated.get("revision"),
                }
            ),
        )
        return updated

    def restore_page(self, page_id: str, *, actor: str, expected_revision: int | None = None) -> dict[str, Any]:
        page = self.get_page(page_id)
        page["status"] = "canonical"
        updated = self.save_page(
            page,
            actor=actor,
            reason="restore",
            origin="user",
            expected_revision=expected_revision,
        )
        tombstone = self.archive_root / f"{page_id}.json"
        if tombstone.exists():
            tombstone.unlink()
        return updated

    @staticmethod
    def _proposal_operation_matches_page(
        operation: Any,
        *,
        page_id: str,
        canonical_key: str,
    ) -> bool:
        if not isinstance(operation, dict):
            return False
        candidates = [operation]
        for key in ("page", "before"):
            value = operation.get(key)
            if isinstance(value, dict):
                candidates.append(value)
        return any(
            str(candidate.get("page_id") or "").strip() == page_id
            or (
                bool(canonical_key)
                and str(candidate.get("canonical_key") or "").strip() == canonical_key
            )
            for candidate in candidates
        )

    def _redact_page_from_proposals(
        self,
        connection: sqlite3.Connection,
        *,
        page_id: str,
        canonical_key: str,
    ) -> list[str]:
        """Remove deleted page snapshots while retaining a minimal review audit."""

        affected: list[str] = []
        rows = connection.execute("SELECT * FROM proposals ORDER BY proposal_id").fetchall()
        for row in rows:
            proposal = self._row_proposal(row) or {}
            operations = list(proposal.get("operations") or [])
            applied_operations = list(proposal.get("applied_operations") or [])
            matching_operation_indexes = {
                index
                for index, operation in enumerate(operations)
                if self._proposal_operation_matches_page(
                    operation,
                    page_id=page_id,
                    canonical_key=canonical_key,
                )
            }
            matching_applied_indexes = {
                index
                for index, operation in enumerate(applied_operations)
                if self._proposal_operation_matches_page(
                    operation,
                    page_id=page_id,
                    canonical_key=canonical_key,
                )
            }
            repair = proposal.get("trigger_kind") == "measurement_repair"
            if repair and page_id in (proposal.get("base_revisions") or {}):
                # A transfer references the source as well as the receiving page.
                matching_operation_indexes.update(range(len(operations)))
            if not matching_operation_indexes and not matching_applied_indexes:
                continue

            redacted = {
                "type": "purged_page",
                "purged": True,
                "message": "This Wiki page was permanently deleted.",
            }
            operations = [
                dict(redacted) if index in matching_operation_indexes else operation
                for index, operation in enumerate(operations)
            ]
            applied_operations = [
                dict(redacted) if index in matching_applied_indexes else operation
                for index, operation in enumerate(applied_operations)
            ]
            base_revisions = dict(proposal.get("base_revisions") or {})
            base_revisions.pop(page_id, None)
            validation = dict(proposal.get("validation") or {})
            validation.pop("source_review", None)
            validation.pop("claim_snapshots", None)
            if repair:
                validation.pop("changes", None)
            warnings = [
                str(item)
                for item in list(validation.get("warnings") or [])
                if page_id not in str(item) and canonical_key not in str(item)
            ]
            warnings.append("A referenced Wiki page was permanently deleted and redacted.")
            validation["warnings"] = warnings
            status = str(proposal.get("status") or "")
            if status in {"pending_review", "draft", "deferred", "rechecking"}:
                status = "superseded"
                validation["valid"] = False
                validation["errors"] = [
                    "This proposal can no longer be applied because a referenced page was permanently deleted."
                ]
            connection.execute(
                "UPDATE proposals SET status=?,base_revisions_json=?,operations_json=?,"
                "validation_json=?,applied_operations_json=?,updated_at=? WHERE proposal_id=?",
                (
                    status,
                    _json(base_revisions),
                    _json(operations),
                    _json(validation),
                    _json(applied_operations),
                    utc_now(),
                    proposal["proposal_id"],
                ),
            )
            affected.append(str(proposal["proposal_id"]))
        return affected

    def purge_page(
        self,
        page_id: str,
        *,
        actor: str,
        expected_revision: int | None = None,
        expected_notes: dict | None = None,
        refresh_indexes: bool = True,
    ) -> dict[str, Any]:
        """Permanently delete one archived Wiki page and all page-owned history.

        Paper Library documents and EvidenceStore records are intentionally not
        deleted because they are independent sources that may support other pages.
        """

        normalized_page_id = str(page_id or "").strip()
        if not normalized_page_id or not SAFE_ID_RE.fullmatch(normalized_page_id):
            raise WikiValidationError("invalid Wiki page_id")

        proposal_ids: list[str] = []
        markdown_path = Path()
        deleted: dict[str, int] = {}
        with self._transaction() as connection:
            page = self._page_in_connection(connection, normalized_page_id)
            if page is None:
                raise WikiNotFoundError(f"Wiki page not found: {normalized_page_id}")
            if str(page.get("status") or "") != "archived":
                raise WikiValidationError(
                    "Only archived Wiki pages can be permanently deleted"
                )
            current_revision = int(page.get("revision") or 0)
            if expected_revision is not None and current_revision != int(expected_revision):
                raise WikiConflictError(
                    "page revision conflict: "
                    f"expected {expected_revision}, current {current_revision}"
                )
            if expected_notes is not None:
                current = self._deletion_pages(connection, page["page_type"], normalized_page_id)[0]
                if any(current[key] != expected_notes[key] for key in ("notes_revision", "drafts")):
                    raise WikiConflictError("个人笔记或草稿已更新，请重新确认删除")

            markdown_path = Path(str(page.get("markdown_path") or ""))
            if markdown_path and not markdown_path.is_absolute():
                markdown_path = self.workdir / markdown_path
            deleted = {
                "claims": int(
                    connection.execute(
                        "SELECT COUNT(*) FROM claims WHERE page_id=?",
                        (normalized_page_id,),
                    ).fetchone()[0]
                ),
                "evidence_links": int(
                    connection.execute(
                        "SELECT COUNT(*) FROM claim_evidence WHERE claim_id IN "
                        "(SELECT claim_id FROM claims WHERE page_id=?)",
                        (normalized_page_id,),
                    ).fetchone()[0]
                ),
                "user_notes": int(
                    connection.execute(
                        "SELECT COUNT(*) FROM page_user_notes WHERE page_id=?",
                        (normalized_page_id,),
                    ).fetchone()[0]
                ),
                "revisions": int(
                    connection.execute(
                        "SELECT COUNT(*) FROM revisions WHERE page_id=?",
                        (normalized_page_id,),
                    ).fetchone()[0]
                ),
                "dependencies": int(
                    connection.execute(
                        "SELECT COUNT(*) FROM dependencies WHERE page_id=?",
                        (normalized_page_id,),
                    ).fetchone()[0]
                ),
            }
            proposal_ids = self._redact_page_from_proposals(
                connection,
                page_id=normalized_page_id,
                canonical_key=str(page.get("canonical_key") or ""),
            )
            deleted["redacted_proposals"] = len(proposal_ids)

            connection.execute("DELETE FROM revisions WHERE page_id=?", (normalized_page_id,))
            # Brief, temporary Agent suggestions can also contain older page
            # labels and quotations, including labels from candidate lists.
            connection.execute("DELETE FROM meta WHERE key LIKE 'verification:%'")
            connection.execute("DELETE FROM note_drafts WHERE page_id=?", (normalized_page_id,))
            connection.execute("DELETE FROM dependencies WHERE page_id=?", (normalized_page_id,))
            connection.execute("DELETE FROM entity_relations WHERE source_page_id=?", (normalized_page_id,))
            connection.execute(
                "UPDATE entity_relations SET target_page_id=NULL WHERE target_page_id=?",
                (normalized_page_id,),
            )
            connection.execute("DELETE FROM events WHERE page_id=?", (normalized_page_id,))
            try:
                connection.execute("DELETE FROM page_fts WHERE page_id=?", (normalized_page_id,))
            except sqlite3.DatabaseError:
                self._fts_available = False
            connection.execute("DELETE FROM meta WHERE key LIKE 'merged:%' AND value=?", (normalized_page_id,))
            connection.execute("DELETE FROM pages WHERE page_id=?", (normalized_page_id,))
            self._event(
                connection,
                "page_purged",
                actor,
                payload={
                    "page_id": normalized_page_id,
                    "deleted": deleted,
                    "source_records_preserved": True,
                },
            )
            self._mark_vector_dirty(connection)

        cleanup_warnings: list[str] = []
        removed_files = 0
        pages_root = self.pages_root.resolve(strict=False)
        if str(markdown_path):
            resolved_markdown = markdown_path.resolve(strict=False)
            try:
                resolved_markdown.relative_to(pages_root)
            except ValueError:
                cleanup_warnings.append("Skipped an unsafe materialized Markdown path")
            else:
                try:
                    if resolved_markdown.is_file() or resolved_markdown.is_symlink():
                        resolved_markdown.unlink()
                        removed_files += 1
                    parent = resolved_markdown.parent
                    if parent != pages_root and parent.is_dir() and not any(parent.iterdir()):
                        parent.rmdir()
                except OSError as exc:
                    cleanup_warnings.append(
                        f"Failed to remove materialized Markdown: {type(exc).__name__}"
                    )

        revision_dir = self.revisions_root / normalized_page_id
        try:
            if revision_dir.exists():
                shutil.rmtree(revision_dir)
                removed_files += 1
        except OSError as exc:
            cleanup_warnings.append(
                f"Failed to remove revision snapshots: {type(exc).__name__}"
            )

        archive_marker = self.archive_root / f"{normalized_page_id}.json"
        try:
            if archive_marker.is_file() or archive_marker.is_symlink():
                archive_marker.unlink()
                removed_files += 1
        except OSError as exc:
            cleanup_warnings.append(
                f"Failed to remove archive marker: {type(exc).__name__}"
            )

        for proposal_id in proposal_ids:
            try:
                self._materialize_proposal(self.get_proposal(proposal_id))
            except Exception as exc:
                cleanup_warnings.append(
                    f"Failed to redact proposal materialization: {type(exc).__name__}"
                )
        if refresh_indexes:
            cleanup_warnings.extend(self.refresh_purge_indexes())
        return {
            "status": "purged",
            "page_id": normalized_page_id,
            "deleted": deleted,
            "removed_file_groups": removed_files,
            "cleanup_warnings": cleanup_warnings,
            "source_records_preserved": True,
        }

    def refresh_purge_indexes(self) -> list[str]:
        """Refresh the exported catalog once per purge, including partial batches."""
        try:
            self._materialize_indexes()
        except Exception as exc:
            return [f"Failed to refresh Wiki materialized indexes: {type(exc).__name__}"]
        return []

    def rollback_page(self, page_id: str, revision: int, *, actor: str) -> dict[str, Any]:
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT snapshot_json FROM revisions WHERE page_id=? AND revision=?",
                (page_id, int(revision)),
            ).fetchone()
        finally:
            connection.close()
        if row is None:
            raise WikiNotFoundError(f"Wiki revision not found: {page_id}@{revision}")
        snapshot = _loads(row["snapshot_json"], {})
        current = self.get_page(page_id)
        snapshot["page_id"] = page_id
        return self.save_page(
            snapshot,
            actor=actor,
            reason=f"rollback_to_revision_{revision}",
            origin="rollback",
            expected_revision=int(current["revision"]),
        )

    def _validate_operations(self, operations: Any, *, require_evidence: bool) -> dict[str, Any]:
        errors: list[str] = []
        warnings: list[str] = []
        if not isinstance(operations, list) or not operations:
            errors.append("proposal operations must be a non-empty list")
            operations = []
        elif len(operations) > 100:
            errors.append("proposal cannot contain more than 100 operations")
        for index, operation in enumerate(operations):
            if not isinstance(operation, dict):
                errors.append(f"operation[{index}] must be an object")
                continue
            op_type = str(operation.get("type") or "")
            if op_type not in ALLOWED_PROPOSAL_OPERATIONS:
                errors.append(f"operation[{index}] has unsupported type: {op_type}")
                continue
            if op_type == "upsert_page":
                page = operation.get("page")
                if not isinstance(page, dict) or not str(page.get("title") or "").strip():
                    errors.append(f"operation[{index}] requires page.title")
                    continue
                for claim_index, claim in enumerate(page.get("claims") or []):
                    if not isinstance(claim, dict) or not str(claim.get("statement") or "").strip():
                        errors.append(f"operation[{index}].claims[{claim_index}] requires statement")
                        continue
                    evidence_ids = _strings(claim.get("evidence_ids"))
                    links = [
                        item for item in claim.get("evidence_links") or [] if isinstance(item, dict)
                    ]
                    for link_index, link in enumerate(links):
                        relation = str(link.get("relation") or "supports")
                        if relation not in ALLOWED_EVIDENCE_RELATIONS:
                            errors.append(
                                f"operation[{index}].claims[{claim_index}]."
                                f"evidence_links[{link_index}] has unsupported relation: {relation}"
                            )
                        evidence_id = str(link.get("evidence_id") or "").strip()
                        if evidence_id and evidence_id not in evidence_ids:
                            evidence_ids.append(evidence_id)
                    if require_evidence and not evidence_ids and not provenance.is_background(claim):
                        warnings.append(
                            f"operation[{index}].claims[{claim_index}] has no evidence and will be unverified"
                        )
            elif not str(operation.get("page_id") or "").strip():
                errors.append(f"operation[{index}] requires page_id")
            elif not SAFE_ID_RE.fullmatch(str(operation.get("page_id") or "").strip()):
                errors.append(f"operation[{index}] has invalid page_id")
        return {"valid": not errors, "errors": errors, "warnings": warnings}

    def stage_proposal(
        self,
        *,
        operations: list[dict[str, Any]],
        trigger_kind: str,
        trigger_doc_ids: list[str] | None,
        created_by: str,
        compiler_version: str = "paper-wiki-1",
        require_evidence: bool = True,
        parent_proposal_id: str = "",
        topic_job_id: str = "",
        topic_sources: list | None = None,
        idempotency_key: str = "",
        warnings: Iterable[str] = (),
        source_mode: str = "",
        reference_source: tuple | None = None,
    ) -> dict[str, Any]:
        prepared_operations: list[dict[str, Any]] = []
        connection = self._connect()
        try:
            base_revisions: dict[str, int] = {}
            reviewed = (measurements.already_reviewed(connection, self.workdir, operations)
                        if trigger_kind == "paper_ingest" else set())
            for raw_operation in operations:
                operation = dict(raw_operation or {})
                if str(operation.get("type") or "") == "upsert_page":
                    page_payload = dict(operation.get("page") or {})
                    if reviewed and page_payload.get("claims"):
                        page_payload["claims"] = [
                            c for c in page_payload["claims"]
                            if not isinstance(c, dict) or c.get("claim_id") not in reviewed
                        ]
                    replace_claim_docs = set(
                        _strings(page_payload.pop("_replace_compiler_claims_for_source_doc_ids", []))
                    )
                    refresh_generated_content = bool(
                        page_payload.pop("_refresh_generated_content", False)
                    )
                    page_id = str(page_payload.get("page_id") or "").strip()
                    row = None
                    if page_id:
                        row = connection.execute(
                            "SELECT * FROM pages WHERE page_id=?", (page_id,)
                        ).fetchone()
                    canonical_key = str(page_payload.get("canonical_key") or "").strip()
                    if row is None and canonical_key:
                        row = connection.execute(
                            "SELECT * FROM pages WHERE canonical_key=?", (canonical_key,)
                        ).fetchone()
                    existing = self._row_page(row)
                    if existing is not None:
                        page_id = str(existing["page_id"])
                        page_payload["page_id"] = page_id
                        before = self._page_in_connection(connection, page_id) or existing
                        operation["before"] = before
                        if trigger_kind == "topic_synthesis":
                            page_payload["page_type"] = before["page_type"]
                        base_revisions[page_id] = int(before["revision"])
                        expected = operation.get("expected_revision")
                        if expected is not None and expected != base_revisions[page_id]:
                            raise WikiConflictError("条目版本已变化，请重新读取后再提交")
                        if trigger_kind in {"paper_ingest", "paper_extraction"}:
                            page_payload["status"] = before["status"]
                            if trigger_kind == "paper_extraction":
                                for field in ("title", "slug", "status", "origin"):
                                    page_payload[field] = before[field]
                                for field in ("summary", "content"):
                                    if before.get(field):
                                        page_payload[field] = before[field]
                            elif page_payload.get("origin") == "configured_entity_extraction":
                                for field in ("title", "slug", "status", "origin", "summary", "content"):
                                    page_payload[field] = before[field]
                            elif before["origin"] == "compiler":
                                if not page_payload.get("summary"):
                                    page_payload["summary"] = before["summary"]
                            elif before["origin"] != "compiler":
                                for field in ("title", "slug", "origin", "summary", "content"):
                                    page_payload[field] = before[field]
                                refresh_generated_content = False
                            for field in ("aliases", "source_doc_ids", "evidence_ids"):
                                page_payload[field] = _strings(
                                    [*(before.get(field) or []), *(page_payload.get(field) or [])]
                                )
                            merged_claims = {
                                str(item.get("claim_id") or ""): dict(item)
                                for item in before.get("claims") or []
                                if str(item.get("claim_id") or "")
                                and not _compiler_claim_matches_source_docs(
                                    dict(item), replace_claim_docs
                                )
                            }
                            for item in page_payload.get("claims") or []:
                                if not isinstance(item, dict):
                                    continue
                                key = str(item.get("claim_id") or "")
                                if not key:
                                    key = "claim-" + _digest(
                                        {
                                            "statement": item.get("statement"),
                                            "evidence_ids": item.get("evidence_ids"),
                                        }
                                    )[:24]
                                    item = {**item, "claim_id": key}
                                prior = merged_claims.get(key)
                                if (trigger_kind == "paper_extraction" or item.get("origin") == "configured_entity_extraction") and prior and all(
                                    prior.get(field) == item.get(field)
                                    for field in ("statement", "scope", "evidence_ids", "origin")
                                ):
                                    continue
                                merged_claims[key] = dict(item)
                            page_payload["claims"] = list(merged_claims.values())
                    canonical_identity = str(
                        page_payload.get("canonical_key")
                        or page_payload.get("page_id")
                        or page_payload.get("title")
                        or "wiki-page"
                    )
                    prepared_claims: list[dict[str, Any]] = []
                    for claim in page_payload.get("claims") or []:
                        if not isinstance(claim, dict):
                            continue
                        prepared_claim = dict(claim)
                        # Match _normalize_claims: a link-only proposal must not
                        # skip the snapshot and publication checks.
                        if "evidence_ids" not in prepared_claim and prepared_claim.get("evidence_links"):
                            prepared_claim["evidence_ids"] = _strings([
                                link.get("evidence_id") for link in prepared_claim["evidence_links"]
                                if isinstance(link, dict) and link.get("evidence_id")
                            ])
                        if not str(prepared_claim.get("claim_id") or "").strip():
                            prepared_claim["claim_id"] = "claim-" + _digest(
                                {
                                    "page": canonical_identity,
                                    "statement": prepared_claim.get("statement"),
                                    "evidence_ids": prepared_claim.get("evidence_ids"),
                                }
                            )[:24]
                        prepared_claims.append(prepared_claim)
                    if "claims" in page_payload:
                        page_payload["claims"] = prepared_claims
                    if refresh_generated_content and (
                        existing is None or str(existing.get("origin") or "") == "compiler"
                    ):
                        operation["generated_content"] = True
                        page_payload["content"] = self._default_content(
                            str(page_payload.get("summary") or ""),
                            prepared_claims,
                        )
                    if isinstance(page_payload.get("content"), str):
                        previous = set(LINK.findall((existing or {}).get("content") or ""))
                        page_payload["content"] = LINK.sub(
                            lambda match: match[0] if match.groups() in previous else match[1],
                            page_payload["content"],
                        )
                    operation["page"] = page_payload
                else:
                    page_id = str(operation.get("page_id") or "").strip()
                if not page_id:
                    prepared_operations.append(operation)
                    continue
                revision_row = connection.execute(
                    "SELECT revision FROM pages WHERE page_id=?", (page_id,)
                ).fetchone()
                base_revisions[page_id] = int(revision_row["revision"] if revision_row else 0)
                prepared_operations.append(operation)
            self._attach_link_candidates(
                connection, prepared_operations, trigger_kind=str(trigger_kind or ""),
            )
        finally:
            connection.close()
        operations = prepared_operations
        import_prefix = ""
        if trigger_kind == "paper_extraction" and idempotency_key:
            import_prefix = "wiki-proposal-" + _digest([trigger_kind, idempotency_key])[:24] + "-"
            review = build_review_model(operations)
            operations = [
                operation for operation, change in zip(operations, review["operations"], strict=True)
                if change["page_fields_changed"] or change["claim_changes"]
            ]
            if not operations:
                connection = self._connect()
                try:
                    row = connection.execute(
                        "SELECT * FROM proposals WHERE proposal_id LIKE ? ORDER BY created_at DESC LIMIT 1",
                        (import_prefix + "%",),
                    ).fetchone()
                    if row:
                        return self.get_proposal(row["proposal_id"])
                finally:
                    connection.close()
        validation = self._validate_operations(operations, require_evidence=require_evidence)
        if reviewed:
            warnings = [w for w in warnings if not re.match(r"^\d+ 条实验测量待(核实|归属)", str(w))]
            warnings.extend(measurements.review_warnings(provenance.selected_claims(build_review_model(operations))))
            warnings.append(f"原文证据未变化，已沿用 {len(reviewed)} 条人工确认的测量。")
        validation["warnings"].extend(warnings)
        if validation["valid"]:
            ids = {eid for claim in provenance.selected_claims(build_review_model(operations))
                   for eid in claim.get("evidence_ids") or []}
            validation["evidence_snapshot"] = provenance.snapshot(self.workdir, ids)
            unavailable = sum(not value for value in validation["evidence_snapshot"].values())
            if unavailable:
                validation["warnings"].append(f"{unavailable} 条证据不可用；请取消勾选相关结论或重新生成建议。")
        proposal_id = "wiki-proposal-" + (
            _digest([trigger_kind, idempotency_key])[:32] if idempotency_key else uuid.uuid4().hex[:16]
        )
        if import_prefix:
            proposal_id = import_prefix + _digest(base_revisions)[:16]
        trigger_docs = _strings(trigger_doc_ids)
        info = source_review.describe(trigger_kind, trigger_docs, operations, mode=source_mode, source=reference_source)
        if info and validation["valid"]:
            validation["source_review"] = info
        proposal_hash = _digest(
            {
                "operations": operations,
                "base_revisions": base_revisions,
                "trigger_doc_ids": trigger_docs,
                "evidence_snapshot": validation.get("evidence_snapshot"),
            }
        )
        status = "pending_review" if validation["valid"] else "draft"
        now = utc_now()
        with self._transaction() as connection:
            # Two server workers can finish generating the same page concurrently.
            # Keep the check and insert under the same short SQLite write lock.
            if trigger_kind == "entity_background" and len(base_revisions) == 1:
                page_id, revision = next(iter(base_revisions.items()))
                pending = connection.execute(
                    "SELECT p.* FROM proposals p, json_each(p.base_revisions_json) base "
                    "WHERE p.status='pending_review' AND p.trigger_kind='entity_background' "
                    "AND base.key=? AND base.value=? LIMIT 1", (page_id, revision),
                ).fetchone()
                if pending:
                    return self._proposal_detail(connection, pending)
            inserted = connection.execute(
                "INSERT INTO proposals(proposal_id,status,trigger_kind,trigger_doc_ids_json,"
                "base_revisions_json,operations_json,validation_json,proposal_hash,compiler_version,"
                "created_by,created_at,updated_at,parent_proposal_id) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(proposal_id) DO NOTHING",
                (
                    proposal_id,
                    status,
                    str(trigger_kind or "manual"),
                    _json(trigger_docs),
                    _json(base_revisions),
                    _json(operations),
                    _json(validation),
                    proposal_hash,
                    compiler_version,
                    created_by,
                    now,
                    now,
                    str(parent_proposal_id or ""),
                ),
            ).rowcount
            if not inserted:
                proposal_id = source_review.active_id(self, connection, proposal_id)
                existing = connection.execute(
                    "SELECT * FROM proposals WHERE proposal_id=?", (proposal_id,)
                ).fetchone()
                return self._proposal_detail(connection, existing)
            self._event(
                connection,
                "proposal_staged",
                created_by,
                proposal_id=proposal_id,
                payload={"status": status, "trigger_kind": trigger_kind},
            )
            if topic_job_id:
                changed = connection.execute(
                    "UPDATE jobs SET status='completed',progress=1,message=?,result_json=?,updated_at=? "
                    "WHERE job_id=? AND job_type='topic_synthesis' AND status='running'",
                    ("整理完成，请审核修改建议", _json({"proposal_id": proposal_id, "sources": topic_sources or []}),
                     now, topic_job_id),
                ).rowcount
                if not changed:
                    raise WikiConflictError("整理任务已结束，未重复生成提案")
            original_id = proposal_id
            if info and status == "pending_review":
                proposal_id = source_review.collect(self, connection, proposal_id, info["key"])
        proposal = self.get_proposal(proposal_id)
        if proposal_id != original_id:
            for pid in (original_id, proposal["parent_proposal_id"]):
                self._materialize_proposal(self.get_proposal(pid))
        self._materialize_proposal(proposal)
        return proposal

    def stage_answer_references(self, *, page_id, revision, statement, records, relations, actor):
        """An explicit, review-only addition. Do not turn the answer into a primary source."""
        page = self.get_page(page_id)
        if page["status"] != "canonical" or page["revision"] != revision:
            raise WikiConflictError("条目已变化，请重新选择")
        if (not 1 <= len(statement) <= 2000 or set(records) != set(relations) or not 1 <= len(records) <= 8
                or any(r.status != "active" or not r.locator or r.source_type not in {"paper", "web", "file", "database"}
                       or relations[eid] not in {"context_only", "supports"} for eid, r in records.items())):
            raise WikiValidationError("请核实结论与原文来源")
        if any(provenance.normalize(c["statement"]) == provenance.normalize(statement) for c in page["claims"]):
            raise WikiValidationError("该条目已有相同结论，请查看已有来源")
        docs = _strings([r.metadata.get("paper_doc_id") or (r.artifact_refs or {}).get("doc_id") or ""
                         for r in records.values() if r.source_type == "paper"])
        versions = {eid: r.source_version for eid, r in records.items()}
        digest = _digest(["answer", page_id, revision, statement, versions, relations])
        key = "claim-" + digest[:24]
        links = [{"evidence_id": eid, "relation": relations[eid], "source_hash": r.content_hash,
                  "source_version": versions[eid], "verified_at": utc_now()} for eid, r in records.items()]
        claim = {"claim_id": key, "statement": statement, "scope": {"source_doc_ids": docs,
                 "source_kind": "answer_references", "entity_section": "补充资料"},
                 "evidence_ids": list(records), "evidence_links": links, "origin": "conversation_correction",
                 "support_status": "partially_supported" if "supports" in relations.values() else "manual_unverified"}
        return self.stage_proposal(
            operations=[{"type": "upsert_page", "page": {**page, "claims": [*page["claims"], claim]},
                         "expected_revision": revision, "corrected_claim_id": key}],
            trigger_kind="conversation_correction", trigger_doc_ids=docs, created_by=actor,
            reference_source=source_review.reference_source(records),
            idempotency_key=digest, warnings=["来自聊天整理；请核对所选引用与结论的关系。"])

    def stage_conversation_claim(
        self,
        *,
        page_id: str,
        revision: int,
        claim_id: str,
        statement: str,
        evidence_ids: list[str],
        actor: str,
        source_kind: str = "paper",
        source_meta: dict[str, Any] | None = None,
        entity_section: str = "",
        profile_fields: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        from tcode_agent.evidence import EvidenceStore

        if type(revision) is not int or revision < 1 or not 1 <= len(statement) <= 2000:
            raise WikiValidationError("请提供最新的页面版本和 1–2000 字的结论")
        if source_kind not in {"paper", "user_confirmation", "web", "database", "file"}:
            raise WikiValidationError("不支持的 Wiki 来源类型")
        ids = _strings(evidence_ids)
        if not 1 <= len(ids) <= 8:
            raise WikiValidationError("请提供 1–8 条可核验的来源证据")
        records = EvidenceStore.get_many(ids, workdir=str(self.workdir))
        source_docs = []
        external_meta = None
        if source_kind != "paper":
            if not isinstance(source_meta, dict) or not source_meta:
                raise WikiValidationError("外部来源缺少确认或访问信息")
            if len(_json(source_meta)) > 8000:
                raise WikiValidationError("外部来源信息过长")
            expected_type = "conversation" if source_kind == "user_confirmation" else source_kind
            for eid in ids:
                record = records.get(eid)
                if record is None or record.status != "active" or record.source_type != expected_type:
                    raise WikiValidationError("外部来源必须引用当前工作区中有效的确认记录、访问摘录或文件摘录")
            external_meta = {
                key: value for key, value in source_meta.items()
                if key not in {"session_id", "message_id", "confirmed_by"}
            }
            external_meta["kind"] = source_kind
        for eid in ids:
            record = records.get(eid)
            if source_kind != "paper":
                break
            if record is None or record.status != "active" or record.source_type != "paper" or not record.locator:
                raise WikiValidationError("更正或补充必须引用当前工作区可定位、有效的论文证据")
            doc_id = (record.artifact_refs or {}).get("doc_id") or next(
                (item.get("doc_id") for item in record.citations or [] if item.get("doc_id")), "",
            )
            if not doc_id:
                raise WikiValidationError("论文证据缺少文档 ID")
            source_docs.append(doc_id)

        page = self.get_page(page_id)
        if page["revision"] != revision or page["status"] == "archived":
            raise WikiConflictError("条目已更新或归档，请重新读取当前条目")
        claims = {claim["claim_id"]: claim for claim in page["claims"]}
        previous = claims.get(claim_id)
        if claim_id and previous is None:
            raise WikiNotFoundError("该结论不属于当前条目")
        if previous and previous["statement"] == statement and set(previous["evidence_ids"]) == set(ids):
            raise WikiValidationError("结论与证据没有变化")
        if not previous and any(claim["statement"] == statement for claim in claims.values()):
            raise WikiValidationError("该陈述已存在，请使用对应结论 ID 补充来源")
        fingerprint = _digest([page_id, revision, claim_id, statement, sorted(ids)])
        key = claim_id or f"claim-{fingerprint[:24]}"
        # A prose correction must not silently reinterpret the structured value
        # of a measurement. Structured corrections belong to its import/review flow.
        if previous and (previous.get("scope") or {}).get("schema"):
            raise WikiValidationError("该结论含结构化数据，请通过对应数据来源修正，不能只改说明文字")
        section = str(entity_section or "").strip()[:80] or (
            previous["scope"]["entity_section"]
            if previous and previous.get("scope", {}).get("entity_section") else ""
        )
        if source_kind == "paper":
            scope = {
                "source_doc_ids": _strings(source_docs),
                **({"entity_section": section} if section else {}),
            }
            support_status = "supported"
            origin = "conversation_correction"
        else:
            scope = {
                "source_kind": source_kind,
                "source_doc_ids": [],
                "external_source": external_meta,
                "entity_section": section or "补充资料",
                **(
                    {"profile_fields": {
                        str(name).strip()[:48]: str(value).strip()[:500]
                        for name, value in list(profile_fields.items())[:12]
                        if str(name).strip() and str(value).strip()
                    }}
                    if isinstance(profile_fields, dict) else {}
                ),
            }
            support_status = "supported" if source_kind == "user_confirmation" else "partially_supported"
            origin = "user_confirmation" if source_kind == "user_confirmation" else "external_source"
        claims[key] = {
            "claim_id": key, "statement": statement, "scope": scope, "evidence_ids": ids,
            "evidence_links": [{"evidence_id": eid, "relation": "supports"} for eid in ids],
            "origin": origin, "support_status": support_status,
            "confidence": (
                0.9 if source_kind == "user_confirmation" else 0.7
                if source_kind == "file" else 0.65
                if source_kind in {"web", "database"} else 0.8
            ),
        }
        return self.stage_proposal(
            operations=[{"type": "upsert_page", "page": {**page, "claims": list(claims.values())},
                         "expected_revision": revision, "corrected_claim_id": key}],
            trigger_kind="conversation_correction", trigger_doc_ids=_strings(source_docs),
            created_by=actor, idempotency_key=fingerprint,
        )

    def _row_proposal(self, row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        payload = dict(row)
        payload["trigger_doc_ids"] = _loads(payload.pop("trigger_doc_ids_json", "[]"), [])
        payload["base_revisions"] = _loads(payload.pop("base_revisions_json", "{}"), {})
        payload["operations"] = _loads(payload.pop("operations_json", "[]"), [])
        payload["validation"] = _loads(payload.pop("validation_json", "{}"), {})
        payload["review_selection"] = _loads(payload.pop("review_selection_json", "{}"), {})
        payload["applied_operations"] = _loads(payload.pop("applied_operations_json", "[]"), [])
        return payload

    def _proposal_detail(self, connection, row):
        proposal = self._row_proposal(row)
        if proposal:
            source_review.detail(self, connection, proposal)
            if proposal.get("superseded_by"):
                proposal["current_proposal_id"] = source_review.active_id(self, connection, proposal["proposal_id"])
            proposal["review_model"] = build_review_model(list(proposal.get("operations") or []))
            if proposal["status"] == "deferred":
                from . import review_remainder
                proposal["disposition"] = review_remainder.state(connection, proposal["proposal_id"])
                event = connection.execute("SELECT payload_json FROM events WHERE event_type='review_held' "
                                           "AND proposal_id=? ORDER BY rowid DESC LIMIT 1",
                                           (proposal["proposal_id"],)).fetchone()
                if event:
                    proposal["hold_reasons"] = _loads(event[0], {}).get("reasons", {})
        return proposal

    def get_proposal(self, proposal_id: str) -> dict[str, Any]:
        connection = self._connect()
        try:
            proposal = self._proposal_detail(connection,
                connection.execute("SELECT * FROM proposals WHERE proposal_id=?", (proposal_id,)).fetchone()
            )
        finally:
            connection.close()
        if proposal is None:
            raise WikiNotFoundError(f"Wiki proposal not found: {proposal_id}")
        return proposal

    def interrupted_review_votes(self, proposal):
        from . import review_remainder
        return review_remainder.interrupted_votes(self, proposal)

    def review_snapshot(self, proposal_id, *, expected_hash):
        """Check the open version without rebuilding the (potentially large) review model."""
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT m.value FROM proposals p JOIN meta m ON m.key='review:' || p.proposal_id "
                "WHERE p.proposal_id=? AND p.status='pending_review' AND p.proposal_hash=?",
                (proposal_id, expected_hash),
            ).fetchone()
            result = _loads(row["value"], {}) if row else {}
            return result if result.get("hash") == expected_hash else {}
        finally:
            connection.close()

    def pending_changes_for_page(self, page: dict[str, Any]) -> list[dict[str, Any]]:
        connection = self._connect()
        try:
            candidates = connection.execute(
                "SELECT p.proposal_id, item.value AS operation FROM proposals p, json_each(p.operations_json) item "
                "WHERE p.status = 'pending_review' "
                "AND json_extract(item.value, '$.page.page_id') = ? "
                "AND json_extract(p.base_revisions_json, '$.' || ?) = ? "
                "ORDER BY (p.trigger_kind = 'entity_background') DESC, p.updated_at DESC LIMIT 20",
                (page["page_id"], page["page_id"], page["revision"]),
            ).fetchall()
        finally:
            connection.close()
        pending = []
        for candidate in candidates:
            review = build_review_model([_loads(candidate["operation"], {})])["operations"][0]
            changes = review["claim_changes"]
            if changes:
                # A proposal also carries unchanged, previously approved claims.
                # Only a changed model claim should block another generation.
                background_count = sum(
                    1 for change in changes
                    if ((change.get("after") or {}).get("scope") or {}).get("source_kind") == "model_knowledge"
                )
                item = {"proposal_id": candidate["proposal_id"], "record_count": len(changes)}
                if background_count:
                    item["background_count"] = background_count
                pending.append(item)
        return pending

    def list_proposals(self, *, status: str = "", limit: int = 50, offset: int = 0) -> dict[str, Any]:
        safe_limit = max(1, min(200, int(limit)))
        connection = self._connect()
        try:
            if status:
                rows = connection.execute(
                    "SELECT * FROM proposals WHERE status=? ORDER BY updated_at DESC,proposal_id LIMIT ? OFFSET ?",
                    (status, safe_limit+1, max(0,offset)),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM proposals WHERE status!='rechecking' ORDER BY (status='pending_review') DESC,updated_at DESC,proposal_id LIMIT ? OFFSET ?",
                    (safe_limit+1, max(0,offset)),
                ).fetchall()
            proposals: list[dict[str, Any]] = []
            undone = {r[0] for r in connection.execute("SELECT proposal_id FROM events WHERE event_type='review_batch_undone'")}
            for row in rows[:safe_limit]:
                proposal = self._row_proposal(row) or {}
                proposal["undone"] = proposal["proposal_id"] in undone
                pages = [op.get("page") or {} for op in proposal["operations"]]
                proposal["display_title"] = next((p["title"] for p in pages if p.get("title")), "")
                source = source_review.summary(proposal)
                if source:
                    proposal["source_review"] = source
                    proposal["display_title"] = source["title"] or proposal["display_title"]
                    proposal["validation"].pop("source_review", None)
                proposal["claim_count"] = sum(len(p.get("claims") or []) for p in pages)
                # A rebased proposal includes the already-published baseline.
                # Only diff existing pages; new pages have no baseline to diff.
                proposal["claim_change_count"] = sum(
                    build_review_model([op])["change_count"] if op.get("before")
                    else len((op.get("page") or {}).get("claims") or [])
                    for op in proposal["operations"]
                )
                if proposal["trigger_kind"] == "measurement_repair":
                    proposal["validation"].pop("changes", None)  # full diff is loaded only from history
                proposal["operation_count"] = len(proposal.get("operations") or [])
                if proposal["status"] == "deferred":
                    from . import review_remainder
                    info = review_remainder.state(connection, proposal["proposal_id"])
                    proposal["unaccepted"] = review_remainder.summary(info, proposal["claim_change_count"])
                proposal["validation"].pop("remainder", None)
                proposal.pop("operations", None)
                proposal.pop("applied_operations", None)
                proposal.pop("review_selection", None)
                # Provenance is needed on the detail/approval path, never for a queue row.
                proposal["validation"].pop("evidence_snapshot", None)
                proposal["validation"].pop("claim_snapshots", None)
                proposals.append(proposal)
            return {"proposals": proposals, "count": len(proposals), "has_more": len(rows)>safe_limit}
        finally:
            connection.close()

    def add_proposal_warning(self, proposal_id: str, warning: str) -> None:
        text = str(warning or "").strip()[:500]
        if not text:
            return
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM proposals WHERE proposal_id=?", (str(proposal_id or ""),),
            ).fetchone()
            if row is None:
                raise WikiNotFoundError(f"Wiki proposal not found: {proposal_id}")
            proposal = self._row_proposal(row)
            validation = dict(proposal.get("validation") or {})
            warnings = [
                str(item).strip() for item in list(validation.get("warnings") or [])
                if str(item).strip()
            ]
            if text not in warnings:
                warnings.append(text)
            validation["warnings"] = warnings[:20]
            connection.execute(
                "UPDATE proposals SET validation_json=?,updated_at=? WHERE proposal_id=?",
                (_json(validation), utc_now(), str(proposal_id or "")),
            )

    def recent_auto_updates(self, *, limit: int = 10) -> dict[str, Any]:
        safe_limit = max(1, min(50, int(limit or 10)))
        connection = self._connect()
        try:
            rows = connection.execute(
                "SELECT event_id,page_id,proposal_id,payload_json,created_at FROM events "
                "WHERE event_type='wiki_auto_update' ORDER BY created_at DESC LIMIT ?",
                (safe_limit,),
            ).fetchall()
            updates: list[dict[str, Any]] = []
            for row in rows:
                payload = _loads(row["payload_json"], {})
                page_id = str(row["page_id"] or "")
                page_row = connection.execute(
                    "SELECT revision,status FROM pages WHERE page_id=?", (page_id,),
                ).fetchone()
                can_undo = bool(
                    page_row
                    and str(page_row["status"] or "") != "archived"
                    and int(page_row["revision"] or 0) == int(payload.get("applied_revision") or 0)
                )
                updates.append({
                    "event_id": str(row["event_id"]),
                    "page_id": page_id,
                    "proposal_id": str(row["proposal_id"] or ""),
                    "page_title": str(payload.get("page_title") or ""),
                    "statement": str(payload.get("statement") or ""),
                    "source_title": str(payload.get("source_title") or ""),
                    "source_locator": str(payload.get("source_locator") or ""),
                    "created_at": str(row["created_at"] or ""),
                    "can_undo": can_undo,
                })
            return {"updates": updates, "count": len(updates)}
        finally:
            connection.close()

    def undo_auto_update(self, event_id: str, *, actor: str) -> dict[str, Any]:
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM events WHERE event_id=? AND event_type='wiki_auto_update'",
                (str(event_id or ""),),
            ).fetchone()
            if row is None:
                raise WikiNotFoundError("自动更新记录不存在")
            payload = _loads(row["payload_json"], {})
            page_id = str(row["page_id"] or payload.get("page_id") or "")
            page_row = connection.execute(
                "SELECT revision,status FROM pages WHERE page_id=?", (page_id,),
            ).fetchone()
            if page_row is None:
                raise WikiNotFoundError("自动更新的页面不存在")
            if str(page_row["status"] or "") == "archived":
                raise WikiConflictError("页面已归档，无法自动撤销")
            if int(page_row["revision"] or 0) != int(payload.get("applied_revision") or 0):
                raise WikiConflictError("页面已有新修改，无法自动撤销")
            previous_revision = int(payload.get("previous_revision") or 0)
            if previous_revision < 1:
                raise WikiConflictError("缺少可恢复的历史版本")
        page = self.rollback_page(page_id, previous_revision, actor=actor)
        with self._transaction() as connection:
            self._event(
                connection,
                "wiki_auto_update_undone",
                actor,
                page_id=page_id,
                proposal_id=str(row["proposal_id"] or ""),
                payload={"auto_update_event_id": str(event_id or "")},
            )
        return page

    def index_file_source_rows(
        self,
        *,
        source_id: str,
        path: str,
        rows: Iterable[dict[str, Any]],
        title: str = "",
        limit: int = 50_000,
    ) -> int:
        safe_limit = max(1, min(50_000, int(limit or 50_000)))
        source = str(source_id or "").strip()
        relative = str(path or "").strip()
        if not source or not relative:
            return 0
        now = utc_now()
        with self._transaction() as connection:
            connection.execute(
                "DELETE FROM file_source_rows WHERE source_id=? AND path=?", (source, relative),
            )
            count = 0
            for row in rows:
                if count >= safe_limit:
                    break
                text = str(row.get("text") or "").strip()
                locator = str(row.get("locator") or "").strip()
                if not text or not locator:
                    continue
                row_id = f"{source}:{locator}"
                connection.execute(
                    "INSERT OR REPLACE INTO file_source_rows("
                    "row_id,source_id,path,title,locator,text,sheet,created_at"
                    ") VALUES(?,?,?,?,?,?,?,?)",
                    (
                        row_id, source, relative, str(title or "").strip()[:300],
                        locator, text, str(row.get("sheet") or "").strip(), now,
                    ),
                )
                count += 1
            return count

    def search_file_source_rows(
        self,
        query: str,
        *,
        source_id: str = "",
        limit: int = 20,
        match_any: bool = False,
    ) -> dict[str, Any]:
        tokens = re.findall(r"[\w\u4e00-\u9fff]+", str(query or ""))
        if not tokens:
            return {"rows": [], "count": 0}
        safe_limit = max(1, min(50, int(limit or 20)))
        fts_query = (" OR " if match_any else " ").join(tokens[:12])
        conditions = ["file_source_rows_fts MATCH ?"]
        values: list[Any] = [fts_query]
        if str(source_id or "").strip():
            conditions.append("r.source_id=?")
            values.append(str(source_id).strip())
        values.append(safe_limit)
        connection = self._connect()
        try:
            rows = connection.execute(
                "SELECT r.locator,r.text,r.sheet,r.path,r.source_id,r.title "
                "FROM file_source_rows_fts f JOIN file_source_rows r ON r.rowid=f.rowid "
                f"WHERE {' AND '.join(conditions)} ORDER BY rank LIMIT ?",
                values,
            ).fetchall()
            return {"rows": [dict(row) for row in rows], "count": len(rows)}
        finally:
            connection.close()

    def infer_file_source_row(self, statement: str, *, limit: int = 1) -> dict[str, Any]:
        tokens = re.findall(r"[\w\u4e00-\u9fff]+", str(statement or ""))
        rows: list[dict[str, Any]] = []
        matched = False
        if tokens:
            result = self.search_file_source_rows(
                " ".join(tokens[:12]), limit=max(1, int(limit or 1)), match_any=True,
            )
            rows = list(result.get("rows") or [])
            matched = bool(rows)
        if not rows:
            connection = self._connect()
            try:
                latest = connection.execute(
                    "SELECT locator,text,sheet,path,source_id,title FROM file_source_rows "
                    "ORDER BY created_at DESC, rowid DESC LIMIT 1"
                ).fetchone()
                if latest is not None:
                    rows = [dict(latest)]
            finally:
                connection.close()
        if not rows:
            return {"row": None, "matched": False}
        row = dict(rows[0])
        row["title"] = str(row.get("title") or "") or Path(str(row.get("path") or "")).name
        return {"row": row, "matched": matched}

    def file_source_row_count(self, source_id: str = "") -> int:
        connection = self._connect()
        try:
            if str(source_id or "").strip():
                row = connection.execute(
                    "SELECT COUNT(*) FROM file_source_rows WHERE source_id=?",
                    (str(source_id).strip(),),
                ).fetchone()
            else:
                row = connection.execute("SELECT COUNT(*) FROM file_source_rows").fetchone()
            return int(row[0] if row else 0)
        finally:
            connection.close()

    def _referenced_evidence_ids(self) -> set[str]:
        from tcode_agent.evidence import EvidenceStore

        connection = self._connect()
        try:
            rows = connection.execute("SELECT evidence_ids_json FROM claims").fetchall()
            pending = connection.execute(
                "SELECT operations_json FROM proposals WHERE status='pending_review'"
            ).fetchall()
        finally:
            connection.close()
        # A bookmark is a retention reference, even if the user never creates a Wiki page.
        with EvidenceStore._open(str(self.workdir)) as db:
            referenced = {row[0] for row in db.execute("SELECT evidence_id FROM evidence_bookmarks")}
        for row in rows:
            for evidence_id in _loads(row["evidence_ids_json"], []):
                text = str(evidence_id or "").strip()
                if text:
                    referenced.add(text)
        for row in pending:
            for operation in _loads(row["operations_json"], []):
                page = operation.get("page") if isinstance(operation, dict) else {}
                for claim in (page or {}).get("claims") or []:
                    for evidence_id in claim.get("evidence_ids") or []:
                        text = str(evidence_id or "").strip()
                        if text:
                            referenced.add(text)
        return referenced

    @staticmethod
    def _file_evidence_age_days(value: str) -> float:
        try:
            parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return max(0.0, (datetime.now(timezone.utc) - parsed).total_seconds() / 86400)
        except Exception:
            return 0.0

    def maybe_cleanup_file_evidence(
        self,
        *,
        ttl_days: int = 30,
        quota_bytes: int = 2 * 1024 * 1024 * 1024,
    ) -> dict[str, Any]:
        last = self._meta_value("file_evidence_last_cleanup", "")
        if last:
            try:
                parsed = datetime.fromisoformat(last.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                if (datetime.now(timezone.utc) - parsed).total_seconds() < 86400:
                    return {"skipped": True, "storage": self.file_evidence_storage()}
            except Exception:
                pass
        result = self.cleanup_file_evidence(ttl_days=ttl_days, quota_bytes=quota_bytes)
        self._set_meta_value("file_evidence_last_cleanup", utc_now())
        return result

    def file_evidence_storage(self) -> dict[str, Any]:
        from tcode_agent.evidence import EvidenceStore

        records = EvidenceStore.load(workdir=str(self.workdir), source_type="file")
        referenced = self._referenced_evidence_ids()
        auto = [
            record for record in records
            if bool((record.metadata or {}).get("auto_captured"))
        ]
        unreferenced = [record for record in auto if record.evidence_id not in referenced]
        file_root = Path(self.workdir) / "wiki-sources"
        file_bytes = sum(
            path.stat().st_size for path in file_root.glob("*")
            if path.is_file()
        ) if file_root.is_dir() else 0
        unreferenced_ids = {record.evidence_id for record in unreferenced}
        files: dict[str, dict[str, Any]] = {}
        for record in records:
            relative = str((record.artifact_refs or {}).get("file_path") or "").strip()
            if not relative:
                continue
            external = (record.metadata or {}).get("external_source")
            external_title = external.get("title") if isinstance(external, dict) else ""
            item = files.setdefault(relative, {
                "path": relative,
                "title": str(external_title or Path(relative).name),
                "bytes": 0,
                "evidence_count": 0,
                "unreferenced_count": 0,
            })
            item["evidence_count"] += 1
            if record.evidence_id in unreferenced_ids:
                item["unreferenced_count"] += 1
        if file_root.is_dir():
            for path in file_root.glob("*"):
                if not path.is_file():
                    continue
                relative = path.relative_to(Path(self.workdir)).as_posix()
                if relative not in files:
                    files[relative] = {
                        "path": relative,
                        "title": path.name,
                        "bytes": path.stat().st_size,
                        "evidence_count": 0,
                        "unreferenced_count": 0,
                    }
        for relative, item in files.items():
            path = (Path(self.workdir) / relative).resolve()
            try:
                path.relative_to(file_root.resolve())
            except ValueError:
                continue
            if path.is_file():
                item["bytes"] = path.stat().st_size
        return {
            "file_evidence_count": len(records),
            "auto_captured_count": len(auto),
            "unreferenced_auto_count": len(unreferenced),
            "file_bytes": file_bytes,
            "evidence_bytes": sum(len(record.content.encode("utf-8")) for record in records),
            "quota_bytes": 2 * 1024 * 1024 * 1024,
            "ttl_days": 30,
            "files": sorted(
                files.values(), key=lambda item: (-int(item["bytes"]), str(item["title"]))
            )[:10],
        }

    def cleanup_file_evidence(
        self,
        *,
        ttl_days: int = 30,
        quota_bytes: int = 2 * 1024 * 1024 * 1024,
    ) -> dict[str, Any]:
        from tcode_agent.evidence import EvidenceStore

        safe_ttl = max(1, min(3650, int(ttl_days or 30)))
        safe_quota = max(0, int(quota_bytes or 0))
        records = EvidenceStore.load(workdir=str(self.workdir), source_type="file")
        referenced = self._referenced_evidence_ids()
        candidates = [
            record for record in records
            if bool((record.metadata or {}).get("auto_captured"))
            and record.evidence_id not in referenced
        ]
        candidates.sort(key=lambda record: str(
            (record.metadata or {}).get("last_used_at") or record.created_at or ""
        ))
        delete_ids: list[str] = []
        for record in candidates:
            last_used = str((record.metadata or {}).get("last_used_at") or "")
            if self._file_evidence_age_days(last_used or record.created_at) >= safe_ttl:
                delete_ids.append(record.evidence_id)
        remaining_candidates = [
            record for record in candidates if record.evidence_id not in set(delete_ids)
        ]
        file_root = Path(self.workdir) / "wiki-sources"
        file_bytes = sum(
            path.stat().st_size for path in file_root.glob("*")
            if path.is_file()
        ) if file_root.is_dir() else 0
        freed_bytes = 0
        for record in remaining_candidates:
            if file_bytes <= safe_quota:
                break
            delete_ids.append(record.evidence_id)
            path_value = str((record.artifact_refs or {}).get("file_path") or "").strip()
            if path_value:
                path = (Path(self.workdir) / path_value).resolve()
                try:
                    path.relative_to(file_root.resolve())
                except ValueError:
                    path = None
                if path and path.is_file():
                    file_bytes -= path.stat().st_size
        deleted = 0
        if delete_ids:
            # Check again in the deletion transaction in case a bookmark was just added.
            with self._transaction():
                candidates_now = set(delete_ids) - self._referenced_evidence_ids()
                deleted = EvidenceStore.delete_many(candidates_now, workdir=str(self.workdir), keep_bookmarks=True)
        remaining = EvidenceStore.load(workdir=str(self.workdir), source_type="file")
        remaining_paths = {
            str((record.artifact_refs or {}).get("file_path") or "").strip()
            for record in remaining
            if str((record.artifact_refs or {}).get("file_path") or "").strip()
        }
        deleted_files = 0
        removed_paths: list[str] = []
        if file_root.is_dir():
            for path in file_root.glob("*"):
                if not path.is_file():
                    continue
                relative = path.relative_to(Path(self.workdir)).as_posix()
                if relative in remaining_paths:
                    continue
                try:
                    size = path.stat().st_size
                    path.unlink()
                    deleted_files += 1
                    freed_bytes += size
                    removed_paths.append(relative)
                except OSError:
                    continue
        if removed_paths:
            with self._transaction() as connection:
                for relative in removed_paths:
                    connection.execute("DELETE FROM file_source_rows WHERE path=?", (relative,))
        storage = self.file_evidence_storage()
        return {
            "deleted_evidence": deleted,
            "deleted_files": deleted_files,
            "freed_bytes": freed_bytes,
            "storage": storage,
        }

    def _apply_reviewed_entity_links(self, connection, proposal, applied, selection, links):
        if not isinstance(links, dict):
            raise WikiValidationError("实体链接审核格式无效")
        selected = {}
        remaining = iter(applied)
        for item, original in zip(selection["operations"], proposal["operations"], strict=True):
            index = item["operation_index"]
            if original["type"] != "upsert_page" or not original.get("before"):
                included = item["include_operation"]
            else:
                included = item["include_page_fields"] or item["accepted_claim_change_ids"]
            if included:
                selected[index] = next(remaining)

        drafts = {}
        draft_keys = set()
        archived = {
            op["page_id"] for op in applied if op["type"] == "archive_page"
        }
        for index, operation in selected.items():
            page = operation.get("page")
            if not page or page.get("page_id"):
                continue
            # A newly staged operation must not silently overwrite a page
            # created after staging, including one with the default key.
            page_type = str(page.get("page_type") or DEFAULT_ENTITY_TYPE).strip() or DEFAULT_ENTITY_TYPE
            if not ENTITY_TYPE_ID_RE.fullmatch(page_type):
                raise WikiValidationError("实体类型 ID 格式无效")
            slug = _slug(page.get("slug") or page.get("title"), "page")
            key = page.get("canonical_key") or f"{page_type}:{slug}"
            if key in draft_keys or connection.execute(
                "SELECT 1 FROM pages WHERE canonical_key=?", (key,)
            ).fetchone():
                raise WikiConflictError("Proposal 中的新条目已存在，请重新生成 Proposal")
            draft_keys.add(key)
            drafts[f"@{index}"] = f"wiki-{uuid.uuid4().hex[:16]}"

        for item in selection["operations"]:
            index = item["operation_index"]
            page = selected.get(index, {}).get("page")
            if not page:
                continue
            choices = links.get(str(index), [])
            if not isinstance(choices, list) or len(choices) > 50:
                raise WikiValidationError("每次最多确认 50 条实体链接")
            original = proposal["operations"][index]
            draft_body = original["page"].get("content") or ""
            if proposal["trigger_kind"] == "topic_synthesis":
                draft_body = self._default_content("", original["page"].get("claims") or [])
            content = page.get("content") or ""
            if choices and (not original.get("before") or item["include_page_fields"]):
                if (proposal["trigger_kind"] == "topic_synthesis" or original.get("generated_content")) and content != draft_body:
                    # Topic publication rebuilds the body using only accepted
                    # claims. Carry a choice over only on an unambiguous line.
                    retained = []
                    for choice in choices:
                        if not isinstance(choice, dict) or type(choice.get("start")) is not int:
                            raise WikiValidationError("实体链接选择无效")
                        start = choice["start"]
                        if not 0 <= start < len(draft_body):
                            raise WikiValidationError("实体链接位置无效")
                        line_start = draft_body.rfind("\n", 0, start) + 1
                        line = draft_body[line_start:].split("\n", 1)[0]
                        positions = [
                            match.start() for match in re.finditer(
                                r"(?m)^" + re.escape(line) + r"$", content,
                            )
                        ]
                        if len(positions) == 1:
                            retained.append({**choice, "start": positions[0] + start - line_start})
                    choices = retained
                elif content != draft_body:
                    raise WikiConflictError("待应用正文已变化，请重新审核实体链接")
                if any(isinstance(choice, dict) and isinstance(choice.get("page_id"), str)
                       and choice["page_id"] in archived for choice in choices):
                    raise WikiConflictError("目标 Wiki 页面将被归档，请重新选择")
                rejected_statements = {
                    str(claim.get("statement") or "") for claim in original["page"].get("claims", [])
                } - {str(claim.get("statement") or "") for claim in page.get("claims", [])}
                if rejected_statements:
                    def in_rejected_claim(choice):
                        if not isinstance(choice, dict) or type(choice.get("start")) is not int:
                            return False
                        start = choice["start"]
                        return any(
                            match.start() <= start < match.end()
                            for statement in rejected_statements if statement
                            for match in re.finditer(re.escape(statement), content)
                        )

                    choices = [choice for choice in choices if not in_rejected_claim(choice)]
                page["content"] = self._insert_entity_links(
                    connection, content, choices, source_id=page.get("page_id", ""), drafts=drafts,
                )
            # Keep original selection and revision checks keyed to existing IDs.
            if (allocated := drafts.get(f"@{index}")):
                selected[index]["allocated_page_id"] = allocated

    def _sync_entity_relations(self, connection, proposal, applied_operations):
        """Materialize accepted relation claims after pages receive real IDs."""
        if proposal.get("trigger_kind") not in {"configured_entity_extraction", "paper_ingest", "paper_extraction"}:
            return
        now = utc_now()
        for operation in applied_operations:
            page = dict(operation.get("page") or {})
            if not page.get("_sync_relations"):
                continue
            source_id = str(page.get("page_id") or operation.get("allocated_page_id") or "")
            if not source_id:
                row = connection.execute(
                    "SELECT page_id FROM pages WHERE canonical_key=?",
                    (str(page.get("canonical_key") or ""),),
                ).fetchone()
                source_id = str(row["page_id"]) if row else ""
            if not source_id:
                continue
            docs = _strings(page.get("source_doc_ids"))
            for doc_id in docs:
                connection.execute(
                    "DELETE FROM entity_relations WHERE source_page_id=? AND source_doc_id=?",
                    (source_id, doc_id),
                )
            for claim in page.get("claims") or []:
                scope = dict(claim.get("scope") or {})
                if scope.get("schema") != "tcode.wiki-relation/v1":
                    continue
                target_key = str(scope.get("target_canonical_key") or "").strip()
                target_page_id = None
                if target_key:
                    target = connection.execute(
                        "SELECT page_id,status FROM pages WHERE canonical_key=?", (target_key,),
                    ).fetchone()
                    if target is not None and target["status"] != "archived":
                        target_page_id = str(target["page_id"])
                predicate = str(scope.get("predicate") or "").strip()
                target_name = str(scope.get("target_name") or "").strip()
                target_type = str(scope.get("target_type") or "").strip()
                if not predicate or not target_name or not target_type:
                    continue
                relation_id = "rel-" + _digest([
                    source_id, predicate, target_key or target_name, str(scope.get("source_doc_id") or ""),
                ])[:32]
                connection.execute(
                    "INSERT OR REPLACE INTO entity_relations("
                    "relation_id,source_page_id,predicate,target_page_id,target_name,target_type,"
                    "evidence_ids_json,source_doc_id,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (relation_id, source_id, predicate, target_page_id, target_name, target_type,
                     _json(_strings(claim.get("evidence_ids"))), str(scope.get("source_doc_id") or ""), now),
                )

    def page_relations(
        self, page_id: str, *, allowed_page_ids=None, allowed_page_types=None,
    ) -> list[dict[str, Any]]:
        scope, scope_args = self._page_scope_condition(
            allowed_page_ids, allowed_page_types, alias="tp",
        )
        constraints = ["r.source_page_id=?", "sp.status!='archived'"]
        args: list[Any] = [page_id]
        if scope:
            constraints.append(f"(r.target_page_id IS NULL OR {scope})")
            args.extend(scope_args)
        connection = self._connect()
        try:
            rows = connection.execute(
                "SELECT r.*, tp.title AS target_title, tp.page_type AS resolved_type, "
                "tp.status AS target_status, tp.canonical_key AS target_canonical_key, "
                "tp.aliases_json AS target_aliases_json, sp.title AS source_title "
                "FROM entity_relations r JOIN pages sp ON sp.page_id=r.source_page_id "
                "LEFT JOIN pages tp ON tp.page_id=r.target_page_id "
                f"WHERE {' AND '.join(constraints)} ORDER BY r.predicate, r.target_name",
                args,
            ).fetchall()
            return [
                {
                    "predicate": row["predicate"],
                    "page_id": row["target_page_id"],
                    "title": row["target_title"] or row["target_name"],
                    "page_type": row["resolved_type"] or row["target_type"],
                    "canonical_key": row["target_canonical_key"] or "",
                    "aliases": _loads(row["target_aliases_json"], []) if row["target_page_id"] else [],
                    "available": bool(row["target_page_id"]) and row["target_status"] != "archived",
                    "source_doc_id": row["source_doc_id"],
                }
                for row in rows
            ]
        finally:
            connection.close()

    def resolve_review_conflicts(self, proposal_id, *, actor, expected_hash, choices):
        return source_review.resolve(self, proposal_id, actor=actor, expected_hash=expected_hash, choices=choices)

    def review_identities(self, proposal):
        return review_identity.find(self, proposal)

    def process_review_results(self, proposal_id, **options):
        return review_identity.process(self, proposal_id, **options)

    def verified_review_versions(self, proposal):
        return source_review.verified_versions(self, proposal)

    def delegated_publication(self, *args):
        from .review_publication import Publication
        return Publication(self, *args)

    def review_remainder(self, pid, actor, body, **options):
        from . import review_remainder
        return review_remainder.handle(self, pid, actor, body, **options)

    def recover_publication(self, job):
        from .review_publication import recover
        return recover(self, job)

    def resolve_review_identity(self, proposal_id, **decision):
        return review_identity.resolve(self, proposal_id, **decision)

    def revise_review_claim(self, proposal_id, *, actor, expected_hash, change_id=None, statement=None, target=None,
                            measurement_ids=None, correction=None):
        """Fork a pending proposal, keeping provenance immutable and the original auditable."""
        with self._transaction() as db:
            p = self._row_proposal(db.execute("SELECT * FROM proposals WHERE proposal_id=?", (proposal_id,)).fetchone())
            if not p or p["status"] != "pending_review" or p["proposal_hash"] != expected_hash:
                raise WikiConflictError("提案已变化，请刷新")
            if source_review.conflict_keys(p):
                chosen = set(measurement_ids or [change_id])
                groups = p["validation"]["source_review"]["conflicts"]
                held = {group["current"]["claim_id"] for group in groups}
                if any(c["change_id"] in chosen and c["claim_key"] in held
                       for row in build_review_model(p["operations"])["operations"] for c in row["claim_changes"]):
                    raise WikiConflictError("这条记录有多个版本，请先核对来源分歧")
            if measurement_ids is not None or target is not None:
                from .measurement_review import revise
                if measurement_ids is None:
                    measurement_ids, target = [change_id], {"operation_index": target}
                revise(self, db, p, measurement_ids, target, actor, correction=correction)
                ops = p["operations"]
            else:
                if p["trigger_kind"] != "paper_ingest":
                    raise WikiValidationError("仅支持论文提案")
                ops = p["operations"]
                matches = [(r["operation_index"], c) for r in build_review_model(ops)["operations"]
                           for c in r["claim_changes"] if c["change_id"] == change_id and c["after"]]
                if len(matches) != 1 or not isinstance(statement, str) or not 1 <= len(statement.strip()) <= 2000:
                    raise WikiValidationError("请选择有效结论并填写 1 至 2000 字")
                i, change = matches[0]
                page = ops[i]["page"]
                claim = next(c for c in page["claims"] if c["claim_id"] == change["claim_key"])
                scope = claim.setdefault("scope", {})
                old = claim["statement"]
                if scope.get("metrics"):
                    raise WikiValidationError("结构化测量不支持仅改文字，请重新提取")
                if statement.strip() == old:
                    raise WikiValidationError("尚未修改")
                claim["statement"] = statement.strip()
                scope["reviewed_edit"] = {"actor": actor, "parent": proposal_id}
                op = ops[i]
                draft = op["page"]
                if not op.get("before") or op.get("generated_content"):
                    draft["summary"] = ""
                    draft["content"] = self._default_content("", draft["claims"])
                    op["generated_content"] = True
                elif old in draft.get("content", "") or old in draft.get("summary", ""):
                    raise WikiConflictError("原正文含该结论，需先核对已有正文")
                draft["evidence_ids"] = _strings([e for c in draft["claims"] for e in c.get("evidence_ids", [])])
                op.pop("link_candidates", None)
            validation = self._validate_operations(ops, require_evidence=True)
            if not validation["valid"]:
                raise WikiValidationError("修改后未通过证据校验")
            old_warnings = [w for w in p["validation"].get("warnings", [])
                            if not re.match(r"^\d+ 条实验测量待(核实|归属)|^已人工修订", str(w))]
            pending = list(provenance.selected_claims(build_review_model(ops)))
            validation["warnings"] = [
                *old_warnings, *measurements.review_warnings(pending), "已人工修订，请重新核对；原始抽取提示仅供追溯。",
            ]
            child = "wiki-proposal-" + uuid.uuid4().hex[:16]
            if "evidence_snapshot" in p["validation"]:
                validation["evidence_snapshot"] = p["validation"]["evidence_snapshot"]
            if "source_review" in p["validation"]:
                validation["source_review"] = p["validation"]["source_review"]
            if "claim_snapshots" in p["validation"]:
                validation["claim_snapshots"] = p["validation"]["claim_snapshots"]
            digest = _digest({"operations": ops, "base_revisions": p["base_revisions"],
                              "trigger_doc_ids": p["trigger_doc_ids"], "evidence_snapshot": validation.get("evidence_snapshot"),
                              "claim_snapshots": validation.get("claim_snapshots"), "source_review": validation.get("source_review")})
            now = utc_now()
            db.execute("INSERT INTO proposals(proposal_id,status,trigger_kind,trigger_doc_ids_json,base_revisions_json,"
                       "operations_json,validation_json,proposal_hash,compiler_version,created_by,created_at,updated_at,parent_proposal_id)"
                       " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (child,"pending_review",p["trigger_kind"],_json(p["trigger_doc_ids"]),_json(p["base_revisions"]),
                        _json(ops),_json(validation),digest,p["compiler_version"],actor,now,now,proposal_id))
            db.execute("UPDATE proposals SET status='superseded', superseded_by=?,updated_at=? WHERE proposal_id=?",
                       (child,now,proposal_id))
            self._event(db, "review_claim_changed", actor, proposal_id=child,
                        payload={"parent": proposal_id, "changes": measurement_ids or [change_id]})
        for pid in (proposal_id,child):
            self._materialize_proposal(self.get_proposal(pid))
        return {"proposal_id":child}

    def undo_review_batch(self, proposal_id, *, actor, expected_approval, shared):
        """Append compensating revisions; never rewrite history or newer work."""
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT approval_hash,trigger_kind FROM proposals WHERE proposal_id=? AND status='applied' "
                "AND trigger_kind IN ('paper_ingest','measurement_repair')",
                (proposal_id,),
            ).fetchone()
            if not row or not expected_approval or row["approval_hash"] != expected_approval:
                raise WikiConflictError("审批批次不存在或已变更")
            event = connection.execute(
                "SELECT payload_json FROM events WHERE event_type='proposal_applied' AND proposal_id=?", (proposal_id,)
            ).fetchone()
            batch = _loads(event["payload_json"], {}) if event else {}
            versions = batch.get("applied_revisions", {})
            if not versions or connection.execute(
                "SELECT 1 FROM events WHERE proposal_id=? AND event_type='review_batch_undone'", (proposal_id,)
            ).fetchone():
                raise WikiConflictError("该批次已撤销或缺少版本记录")
            child = batch.get("remaining_proposal_id")
            from . import review_remainder
            if child:
                review_remainder.guard_undo(connection, child)
            review_remainder.undo(self, connection, proposal_id, actor)
            if child and connection.execute(
                "SELECT 1 FROM proposals WHERE proposal_id=? AND status IN ('applied','superseded')", (child,)
            ).fetchone():
                raise WikiConflictError("剩余提案已处理，请先核对后续版本")
            restoring = []
            for pid, revision in versions.items():
                current = self._page_in_connection(connection, pid)
                if not current or current["revision"] != revision or shared(current):
                    raise WikiConflictError("批次含已变更、已删除或已共享页面，未撤销任何内容")
                base = batch.get("base_revisions", {}).get(pid, revision - 1)
                if base == 0:
                    previous = {**current, "status": "archived"}
                else:
                    old = connection.execute(
                        "SELECT snapshot_json FROM revisions WHERE page_id=? AND revision=?", (pid, base)
                    ).fetchone()
                    if not old:
                        raise WikiConflictError("缺少可恢复的历史版本")
                    previous = _loads(old["snapshot_json"], {})
                    previous["page_id"] = pid
                restoring.append((pid, revision, previous))
            if row["trigger_kind"] == "measurement_repair" and batch.get("moved"):
                connection.execute(
                    "DELETE FROM claims WHERE claim_id IN (SELECT value FROM json_each(?)) "
                    "AND page_id IN (SELECT value FROM json_each(?))", (_json(batch["moved"]), _json(list(versions))))
            for pid, revision, previous in restoring:
                self._write_page_in_connection(connection, previous, actor=actor,
                    reason="undo_review:" + proposal_id, origin="rollback", expected_revision=revision)
                connection.execute("DELETE FROM entity_relations WHERE source_page_id=?", (pid,))
                for rel in batch.get("prior_relations", {}).get(pid, []):
                    connection.execute(
                        "INSERT INTO entity_relations(relation_id,source_page_id,predicate,target_page_id,target_name,"
                        "target_type,evidence_ids_json,source_doc_id,created_at) VALUES(:relation_id,:source_page_id,"
                        ":predicate,:target_page_id,:target_name,:target_type,:evidence_ids_json,:source_doc_id,:created_at)", rel)
            if child:
                connection.execute("UPDATE proposals SET status='superseded',updated_at=? WHERE proposal_id=? AND status IN ('pending_review','deferred')",
                                   (utc_now(), child))
            self._event(connection, "review_batch_undone", actor, proposal_id=proposal_id,
                        payload={"page_ids": list(versions)})
            if batch.get("job_id"):
                connection.execute(
                    "UPDATE jobs SET result_json=json_set(result_json,'$.undone',1) WHERE job_id=?",
                    (batch["job_id"],))
        for pid in versions:
            self._materialize_page(self.get_page(pid))
        self._materialize_indexes()
        if child:
            self._materialize_proposal(self.get_proposal(child))
        return {"page_ids": list(versions)}

    def _stage_remaining(self, connection, proposal, selection, touched, actor, *, published=None):
        """Rebase only fields actually published by this transaction."""
        remaining, revisions = [], {}
        written = iter(touched)
        reviews = build_review_model(proposal["operations"])["operations"]
        for original, review, pick in zip(proposal["operations"], reviews, selection["operations"], strict=True):
            accepted = set(pick["accepted_claim_change_ids"])
            new = review["is_new"]
            included = (pick["include_operation"] if new or original["type"] != "upsert_page"
                        else pick["include_page_fields"] or bool(accepted))
            if not included:
                remaining.append(original)
                pid = review["page_id"]
                if pid in proposal["base_revisions"]:
                    revisions[pid] = proposal["base_revisions"][pid]
                continue
            pid = next(written)
            if original["type"] != "upsert_page":
                continue
            deferred = [c for c in review["claim_changes"] if c["change_id"] not in accepted]
            keep_fields = not published and not new and review["page_fields_changed"] and not pick["include_page_fields"]
            if not deferred and not keep_fields:
                continue
            current = (next(op["page"] for op in published if op["page"]["page_id"] == pid)
                       if published else self._page_in_connection(connection, pid))
            target = dict(original["page"] if keep_fields else current)
            target["page_id"] = pid
            by_id = {c["claim_id"]: c for c in current["claims"]}
            for change in deferred:
                if change["after"] is None:
                    by_id.pop(change["claim_key"], None)
                else:
                    by_id[change["claim_key"]] = change["after"]
            target["claims"] = list(by_id.values())
            if original["page"].get("_sync_relations"):
                target["_sync_relations"] = True
            revisions[pid] = current["revision"]
            remaining.append({**original, "before": current, "page": target})
        if not remaining:
            return ""
        child = "wiki-proposal-" + uuid.uuid4().hex[:16]
        docs = proposal["trigger_doc_ids"]
        digest = _digest({"operations": remaining, "base_revisions": revisions, "trigger_doc_ids": docs,
                          "evidence_snapshot": proposal["validation"].get("evidence_snapshot"),
                          "claim_snapshots": proposal["validation"].get("claim_snapshots"),
                          "source_review": proposal["validation"].get("source_review")})
        now = utc_now()
        connection.execute(
            "INSERT INTO proposals(proposal_id,status,trigger_kind,trigger_doc_ids_json,base_revisions_json,"
            "operations_json,validation_json,proposal_hash,compiler_version,created_by,created_at,updated_at,"
            "parent_proposal_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (child, "pending_review", proposal["trigger_kind"], _json(docs), _json(revisions),
             _json(remaining), _json(proposal["validation"]), digest, proposal["compiler_version"],
             proposal["created_by"], now, now, proposal["proposal_id"]),
        )
        self._event(connection, "proposal_staged", actor, proposal_id=child,
                    payload={"remaining_from": proposal["proposal_id"]})
        return child

    def authorized_file_policy(self, page, owner):
        policy = _loads(self._meta_value("review:policy:v1", "{}"), {})
        if (owner and policy.get("actor") == owner and policy.get("version") and policy.get("mode") == "auto"
                and policy.get("auto_files") is True and page.get("page_type") in policy.get("types", [])):
            return policy
        return None

    def approve_and_apply_proposal(
        self,
        proposal_id: str,
        *,
        actor: str,
        expected_hash: str,
        comment: str = "",
        selection: dict[str, Any] | None = None,
        require_new_pages_only: bool = False,
        retain_unselected: bool = False,
        review_policy: dict | None = None,
        approved_low: bool = False,
        file_policy: dict | None = None,
        entity_links: dict[str, Any] | None = None,
        publication=None,
    ) -> dict[str, Any]:
        touched: list[str] = []
        with ExitStack() as guards, self._transaction() as connection:
            if publication is None:
                row = connection.execute("SELECT * FROM proposals WHERE proposal_id=?", (proposal_id,)).fetchone()
                proposal = self._row_proposal(row)
            else:
                proposal, selection = publication.prepare(self, connection)
            if proposal is None:
                raise WikiNotFoundError(f"Wiki proposal not found: {proposal_id}")
            if proposal["status"] != "pending_review":
                raise WikiConflictError(f"proposal is not pending: {proposal['status']}")
            if str(expected_hash or "") != str(proposal["proposal_hash"]):
                raise WikiConflictError("proposal content changed after it was opened for review")
            if require_new_pages_only:
                if str(proposal.get("trigger_kind") or "") != "paper_ingest":
                    raise WikiValidationError("automatic approval is limited to paper ingest")
                operations = list(proposal.get("operations") or [])
                if not operations:
                    raise WikiValidationError("automatic approval requires at least one new Wiki page")
                for operation in operations:
                    if str(operation.get("type") or "") != "upsert_page":
                        raise WikiValidationError("automatic approval only supports new Wiki pages")
                    page_payload = dict(operation.get("page") or {})
                    if str(page_payload.get("page_id") or "").strip() or operation.get("before"):
                        raise WikiConflictError("automatic approval cannot modify an existing Wiki page")
                    page_type = str(page_payload.get("page_type") or DEFAULT_ENTITY_TYPE).strip() or DEFAULT_ENTITY_TYPE
                    if not ENTITY_TYPE_ID_RE.fullmatch(page_type):
                        raise WikiValidationError("自动批准只接受有效实体类型 ID")
                    title = str(page_payload.get("title") or "").strip()
                    slug = _slug(page_payload.get("slug") or title, "page")
                    canonical_key = str(page_payload.get("canonical_key") or "").strip()
                    canonical_key = canonical_key or f"{page_type}:{slug}"
                    existing = connection.execute(
                        "SELECT page_id FROM pages WHERE canonical_key=?",
                        (canonical_key,),
                    ).fetchone()
                    if existing is not None:
                        raise WikiConflictError(
                            f"automatic approval cannot replace existing Wiki page: {canonical_key}"
                        )
            try:
                applied_operations, normalized_selection, review = derive_selected_operations(
                    list(proposal.get("operations") or []),
                    selection,
                )
            except ValueError as exc:
                raise WikiValidationError(str(exc)) from exc
            if not applied_operations:
                raise WikiValidationError("at least one Wiki change must be selected")
            identities = {issue["key"] for issue in review_identity.find(self, proposal, connection)}
            if identities:
                retain_unselected = True
            if any((op.get("page") or {}).get("canonical_key") in identities for op in applied_operations):
                raise WikiConflictError("所选条目有同名或别名重合，请先合并或确认独立创建")
            blocked_keys = source_review.conflict_keys(proposal)
            if blocked_keys:
                held = source_review.conflict_claims(proposal)
                for op, item, pick in zip(proposal["operations"], review["operations"],
                                         normalized_selection["operations"], strict=True):
                    if (op.get("page") or {}).get("canonical_key") not in blocked_keys:
                        continue
                    ids = set(pick["accepted_claim_change_ids"])
                    if any(c["claim_key"] in held and c["change_id"] in ids for c in item["claim_changes"]):
                        raise WikiConflictError("所选结论有来源分歧，请先选择版本")
                    if (item["is_new"] and pick["include_operation"] and not ids
                            or not item["is_new"] and pick["include_page_fields"] and publication is None):
                        raise WikiConflictError("来源分歧解决前，仅可批准没有分歧的结论")
                retain_unselected = True
            if proposal["validation"].get("source_review", {}).get("batches"):
                if file_policy is not None or require_new_pages_only:
                    raise WikiConflictError("同一来源有多批提案，请先审核归并后的内容")
                retain_unselected = True
            selected = list(provenance.selected_claims(review, normalized_selection))
            if any(measurements.blocked(c.get("scope") or {}) for c in selected):
                raise WikiValidationError("请先核实测量数值并确认实体归属，或取消勾选这些记录")
            if any(measurements.blocked(c.get("scope") or {}) for c in provenance.selected_claims(review)):
                retain_unselected = True
            ids = {eid for claim in selected for eid in claim.get("evidence_ids") or []}
            if ids:
                from tcode_agent.evidence import EvidenceStore

                guards.enter_context(EvidenceStore.publication_lock(workdir=str(self.workdir)))
                live = EvidenceStore.get_many(ids, workdir=str(self.workdir))
                from . import review_sources
                automatic = bool(getattr(publication, "job", None))
                pool = review_sources.contexts(live, self.workdir) if automatic else live
                for claim in selected:
                    issue = provenance.review_problem(claim, live, provenance.claim_snapshot(proposal, claim))
                    scope = claim.get("scope") or {}
                    if not issue and automatic and scope.get("review_source"):
                        issue = review_sources.recheck(claim, live, pool)
                    if (not issue and claim.get("origin") == "configured_entity_extraction"
                            and scope.get("schema") == measurements.SCHEMA):
                        issue = measurements.source_issue(scope, live, claim.get("evidence_ids") or [])
                    if issue:
                        raise WikiValidationError(f"{issue}：{claim['statement'][:64]}")
                problem = provenance.document_problem(live.values(), self.workdir)
                if problem:
                    raise WikiValidationError(problem)
                if automatic and len(selected) == 1:
                    before = proposal["operations"][0].get("before") or {}
                    same = review_sources.existing_passage(selected[0], before.get("claims", []),
                                                           live, pool, self.workdir)
                    if same:
                        return {"existing_claim_id": same}
            if file_policy is not None:
                auth = connection.execute("SELECT value FROM meta WHERE key='review:policy:v1'").fetchone()
                dest = applied_operations[0].get("page") if len(applied_operations) == 1 else None
                if (not auth or _loads(auth["value"], {}) != file_policy or file_policy.get("mode") != "auto"
                        or file_policy.get("auto_files") is not True or not dest
                        or dest.get("page_type") not in file_policy.get("types", [])
                        or proposal["trigger_kind"] != "conversation_correction" or len(selected) != 1
                        or selected[0].get("scope", {}).get("source_kind") != "file"):
                    raise WikiConflictError("自动追加文件结论的授权或选项已变化")
            if review_policy is not None:
                auth = connection.execute("SELECT value FROM meta WHERE key='review:policy:v1'").fetchone()
                if not auth or _loads(auth["value"], {}) != review_policy or review_policy.get("mode") != "auto":
                    raise WikiConflictError("自动批准授权已变更")
            if review_policy is not None or approved_low:
                for op in applied_operations:
                    page = op.get("page") or {}
                    if (op["type"] != "upsert_page" or page.get("page_id") or not page.get("claims")
                            or (review_policy is not None and page.get("page_type") not in review_policy["types"])
                            or connection.execute("SELECT 1 FROM pages WHERE canonical_key=?", (page["canonical_key"],)).fetchone()):
                        raise WikiConflictError("自动批准只允许创建已授权的新条目")
                    page.update(summary="", content=self._default_content("", page["claims"]), aliases=[],
                                evidence_ids=_strings([eid for c in page["claims"] for eid in c.get("evidence_ids", [])]))
            original_operations = {
                op["page"]["canonical_key"]: op for op in proposal["operations"]
                if op.get("page", {}).get("canonical_key")
            }
            for operation in applied_operations:
                if operation["type"] != "upsert_page":
                    continue
                page = operation["page"]
                original = original_operations.get(page.get("canonical_key"), {})
                draft = original.get("page") or {}
                is_generated = original.get("generated_content") or (
                    proposal["trigger_kind"] == "paper_ingest" and draft.get("origin") == "compiler"
                    and LINK.sub(r"\1", draft.get("content") or "")
                    == self._default_content(draft.get("summary") or "", draft.get("claims") or [])
                )
                if publication is not None:
                    # Publication rebuilt this page from the locked revision,
                    # not draft fields (including those under dispute).
                    is_generated = False
                elif page.get("canonical_key") in blocked_keys:
                    # A draft summary or generated Markdown may quote disputed material.
                    # Only generate a new body for new pages, never rewrite existing prose.
                    prior = original.get("before") or {}
                    page["summary"] = prior.get("summary", "")
                    page["content"] = prior.get("content", "")
                    is_generated = not prior
                elif proposal["trigger_kind"] == "paper_ingest" and selection is not None and (
                    {c["claim_id"] for c in draft.get("claims", [])} != {c["claim_id"] for c in page.get("claims", [])}
                ):
                    prior = original.get("before") or {}
                    page["summary"] = prior.get("summary", "")
                    if prior and not is_generated:
                        page["content"] = prior.get("content", "")
                    else:
                        is_generated = True
                if is_generated:
                    before = original.get("before") or {}
                    old_lines = {
                        LINK.sub(r"\1", line): line for line in str(before.get("content") or "").splitlines()
                        if LINK.search(line)
                    }
                    body = self._default_content(page.get("summary", ""), page.get("claims", []))
                    page["content"] = "\n".join(old_lines.get(line, line) for line in body.splitlines())
                if proposal["trigger_kind"] == "conversation_correction":
                    if selection is None:
                        raise WikiValidationError("请明确勾选要发布的更正或补充")
                    from tcode_agent.evidence import EvidenceStore

                    prior = {c["claim_id"]: c for c in original.get("before", {}).get("claims", [])}
                    changed = [c for c in page["claims"] if c != prior.get(c["claim_id"])]
                    if not changed:
                        raise WikiValidationError("请明确勾选要发布的更正或补充")
                    ids = {eid for c in changed for eid in c.get("evidence_ids", [])}
                    evidence = EvidenceStore.get_many(ids, workdir=str(self.workdir))
                    if any(not c.get("evidence_ids") for c in changed) or any(
                        eid not in evidence or evidence[eid].status != "active" for eid in ids
                    ):
                        raise WikiValidationError("更正所引用的证据不可用")
                    replacements = {
                        prior[c["claim_id"]]["statement"]: c["statement"] for c in changed
                        if c["claim_id"] in prior and prior[c["claim_id"]]["statement"] != c["statement"]
                    }
                    if replacements:
                        _apply_statement_corrections(page, replacements)
                page["source_doc_ids"] = _strings([
                    *(page.get("source_doc_ids") or []),
                    *((claim.get("scope") or {}).get("source_doc_id") for claim in page.get("claims", [])
                      if claim.get("origin") in {"configured_entity_extraction", "conversation_correction"}),
                    *(doc for claim in page.get("claims", []) if claim.get("origin") == "conversation_correction"
                      for doc in (claim.get("scope") or {}).get("source_doc_ids", [])),
                ])
            configured_claims = {
                claim["claim_id"]
                for operation in proposal["operations"]
                for claim in (operation.get("page") or {}).get("claims", [])
                if claim.get("origin") == "configured_entity_extraction"
            }
            if configured_claims and (selection is None or require_new_pages_only):
                raise WikiValidationError("请明确选择要发布的自定义实体资料")
            prior_claims = {
                claim["claim_id"]: claim
                for operation in proposal["operations"]
                for claim in (operation.get("before") or {}).get("claims", [])
            }
            selected_configured_evidence = set()
            for operation in applied_operations:
                page = operation.get("page") or {}
                if page.get("origin") == "configured_entity_extraction" and not page.get("page_id") and not page.get("claims"):
                    raise WikiValidationError("请为选中的自定义实体至少审核一条资料，或取消创建该条目")
                for claim in page.get("claims", []):
                    if claim["claim_id"] not in configured_claims or prior_claims.get(claim["claim_id"]) == claim:
                        continue
                    scope = claim.get("scope") or {}
                    type_id = scope.get("entity_type")
                    if scope.get("schema") == measurements.SCHEMA:
                        if (page.get("page_type") != type_id or page.get("status") == "archived"
                                or (scope.get("entity") or {}).get("canonical_key") != page.get("canonical_key")):
                            raise WikiValidationError("测量与归属实体不一致，请重新核对")
                        owner = connection.execute(
                            "SELECT page_id FROM claims WHERE claim_id=?", (claim["claim_id"],),
                        ).fetchone()
                        if owner and owner["page_id"] != page.get("page_id"):
                            raise WikiConflictError("该测量已在另一条目发布，请核对归属")
                    rule_row = connection.execute(
                        "SELECT schema_json FROM entity_types WHERE type_id=? AND status='approved'", (type_id,),
                    ).fetchone()
                    from .entity_extraction import effective_extraction
                    rule = effective_extraction({
                        "type_id": type_id, "schema": _loads(rule_row["schema_json"], {}),
                    }) if rule_row else {}
                    if (not rule.get("enabled") or (scope.get("schema") == measurements.SCHEMA
                                                    and not rule.get("standalone", True))):
                        raise WikiConflictError("实体抽取规则已停用，请重新生成 Proposal")
                    if not claim.get("evidence_ids"):
                        raise WikiValidationError("所选自定义实体资料缺少原文证据")
                    selected_configured_evidence.update(claim["evidence_ids"])
            if selected_configured_evidence:
                from tcode_agent.evidence import EvidenceStore

                evidence = EvidenceStore.get_many(selected_configured_evidence, workdir=str(self.workdir))
                if selected_configured_evidence != {item.evidence_id for item in evidence.values() if item.status == "active"}:
                    raise WikiValidationError("所选自定义实体资料的原文证据不可用")
            if proposal["trigger_kind"] == "topic_synthesis":
                for operation in applied_operations:
                    page = operation["page"]
                    if not page.get("page_id") and connection.execute(
                        "SELECT 1 FROM pages WHERE canonical_key=?", (page["canonical_key"],)
                    ).fetchone():
                        raise WikiConflictError("此课题已发布其他版本，请重新整理")
                    # The chat reads page content as well as claims. Rebuild only
                    # from reviewed claims, never the old body or the full draft.
                    page["content"] = self._default_content("", page.get("claims") or [])
                    # trigger_doc_ids on the proposal records the input corpus;
                    # source_doc_ids on the published page records cited papers.
                    docs = [doc for claim in page.get("claims", [])
                            for doc in (claim.get("scope") or {}).get("source_doc_ids", [])]
                    if docs:
                        page["source_doc_ids"] = list(dict.fromkeys(docs))
            if proposal["trigger_kind"] == "paper_extraction":
                if selection is None:
                    raise WikiValidationError("请明确选择要发布的条目与测量记录")
                from tcode_agent.evidence import EvidenceStore

                original_by_page_id = {
                    operation["before"]["page_id"]: operation["before"]
                    for operation in proposal["operations"] if operation.get("before")
                }
                selected_evidence = set()
                for operation in applied_operations:
                    page = operation["page"]
                    original = original_by_page_id.get(page.get("page_id"), {})
                    previous = {
                        claim["claim_id"]: claim
                        for claim in original.get("claims", [])
                    }
                    source_docs = list(page.get("source_doc_ids") or [])
                    for claim in page.get("claims", []):
                        if claim.get("origin") == "paper_extraction":
                            source_docs.append((claim.get("scope") or {}).get("source_doc_id"))
                        if claim.get("origin") != "paper_extraction" or previous.get(claim["claim_id"]) == claim:
                            continue
                        if not claim.get("evidence_ids"):
                            raise WikiValidationError("所选记录缺少原文证据")
                        selected_evidence.update(claim["evidence_ids"])
                        owner = connection.execute(
                            "SELECT page_id FROM claims WHERE claim_id=?", (claim["claim_id"],),
                        ).fetchone()
                        if owner and owner["page_id"] != operation["page"].get("page_id"):
                            raise WikiConflictError("该测量已在另一个条目发布；请先核对原记录的归属")
                    page["source_doc_ids"] = _strings(source_docs)
                records = EvidenceStore.get_many(selected_evidence, workdir=str(self.workdir))
                if selected_evidence != {record.evidence_id for record in records.values() if record.status == "active"}:
                    raise WikiValidationError("所选记录的原文证据不可用")
            if (entity_links or configured_claims or proposal["trigger_kind"] == "paper_extraction") and not require_new_pages_only:
                self._apply_reviewed_entity_links(
                    connection, proposal, applied_operations, normalized_selection, entity_links or {},
                )
            approved_hash = approval_hash(
                proposal_hash=str(proposal["proposal_hash"]),
                selection=normalized_selection,
                applied_operations=applied_operations,
            )
            selected_page_ids: set[str] = set()
            for operation in applied_operations:
                if str(operation.get("type") or "") == "upsert_page":
                    page_id = str((operation.get("page") or {}).get("page_id") or "")
                else:
                    page_id = str(operation.get("page_id") or "")
                if page_id:
                    selected_page_ids.add(page_id)
            for page_id, expected in dict(proposal["base_revisions"]).items():
                if page_id not in selected_page_ids:
                    continue
                row = connection.execute("SELECT revision FROM pages WHERE page_id=?", (page_id,)).fetchone()
                current = int(row["revision"] if row else 0)
                if current != int(expected):
                    raise WikiConflictError(
                        f"proposal is stale for {page_id}: expected revision {expected}, current {current}"
                    )
            if publication is None:
                connection.execute(
                    "UPDATE proposals SET status='approved',reviewed_by=?,review_comment=?,reviewed_at=?,"
                    "updated_at=?,review_selection_json=?,applied_operations_json=?,approval_hash=? "
                    "WHERE proposal_id=?",
                    (actor, comment, utc_now(), utc_now(), _json(normalized_selection),
                     _json(applied_operations), approved_hash, proposal_id),
                )
            for operation in applied_operations:
                op_type = str(operation.get("type") or "")
                if op_type == "upsert_page":
                    page_payload = dict(operation.get("page") or {})
                    if operation.get("allocated_page_id"):
                        page_payload["page_id"] = operation["allocated_page_id"]
                    page_key = str(page_payload.get("page_id") or "").strip()
                    existing_page = (
                        connection.execute("SELECT 1 FROM pages WHERE page_id=?", (page_key,)).fetchone()
                        if page_key else None
                    )
                    if existing_page is None:
                        if page_payload.get("canonical_key") and connection.execute(
                            "SELECT 1 FROM pages WHERE canonical_key=?", (page_payload["canonical_key"],)
                        ).fetchone():
                            raise WikiConflictError("拟新建的条目已存在，请先合并或刷新提案")
                        page_type = str(page_payload.get("page_type") or DEFAULT_ENTITY_TYPE).strip() or DEFAULT_ENTITY_TYPE
                        type_row = connection.execute(
                            "SELECT status FROM entity_types WHERE type_id=?", (page_type,),
                        ).fetchone()
                        if type_row is None or type_row["status"] != "approved":
                            raise WikiValidationError(
                                f"实体类型 {page_type} 未启用，不能创建新页面"
                            )
                    page_id = self._write_page_in_connection(
                        connection,
                        page_payload,
                        actor=actor,
                        reason=f"apply_proposal:{proposal_id}",
                        origin="compiler",
                        expected_revision=(
                            int(proposal["base_revisions"].get(page_payload.get("page_id"), 0))
                            if page_payload.get("page_id")
                            else None
                        ),
                    )
                    touched.append(page_id)
                elif op_type in {"archive_page", "restore_page"}:
                    page_id = str(operation.get("page_id") or "")
                    page = self._page_in_connection(connection, page_id)
                    if page is None:
                        raise WikiNotFoundError(f"Wiki page not found: {page_id}")
                    page["status"] = "archived" if op_type == "archive_page" else "canonical"
                    self._write_page_in_connection(
                        connection,
                        page,
                        actor=actor,
                        reason=f"apply_proposal:{proposal_id}",
                        origin="compiler",
                        expected_revision=int(proposal["base_revisions"].get(page_id, page["revision"])),
                    )
                    touched.append(page_id)
            prior_relations = {pid: [dict(r) for r in connection.execute(
                "SELECT * FROM entity_relations WHERE source_page_id=?", (pid,))] for pid in touched}
            self._sync_entity_relations(connection, proposal, applied_operations)
            if publication is not None:
                return publication.record(self, connection, touched[0], prior_relations, actor)
            remaining_id = ""
            if retain_unselected and selection is not None:
                remaining_id = self._stage_remaining(connection, proposal, normalized_selection, touched, actor)
            now = utc_now()
            connection.execute(
                "UPDATE proposals SET status='applied',applied_at=?,updated_at=? WHERE proposal_id=?",
                (now, now, proposal_id),
            )
            revisions = {pid: connection.execute(
                "SELECT revision FROM pages WHERE page_id=?", (pid,)).fetchone()[0] for pid in touched}
            if file_policy is not None:
                # The undo record belongs to this exact commit, even if another
                # edit lands before the caller reads the page back.
                source = selected[0]["scope"]["external_source"]
                auto_event_id = self._event(
                    connection, "wiki_auto_update", actor, page_id=touched[0], proposal_id=proposal_id,
                    payload={"page_title": dest["title"], "statement": selected[0]["statement"],
                             "source_title": source["title"], "source_locator": source["locator"],
                             "previous_revision": proposal["base_revisions"][touched[0]],
                             "applied_revision": revisions[touched[0]]},
                )
            self._event(
                connection,
                "proposal_applied",
                actor,
                proposal_id=proposal_id,
                payload={
                    "page_ids": touched,
                    "comment": comment,
                    "approval_hash": approved_hash,
                    "prior_relations": prior_relations,
                    "remaining_proposal_id": remaining_id,
                    "applied_revisions": revisions,
                    "selection": normalized_selection,
                },
            )
        for page_id in touched:
            self._materialize_page(self.get_page(page_id))
        self._materialize_indexes()
        applied = self.get_proposal(proposal_id)
        self._materialize_proposal(applied)
        applied["applied_page_ids"] = touched
        if file_policy is not None:
            applied["auto_event_id"] = auto_event_id
        if remaining_id:
            applied["remaining_proposal_id"] = remaining_id
            self._materialize_proposal(self.get_proposal(remaining_id))
        applied["approval_hash"] = approved_hash
        return applied

    def supersede_proposal(
        self,
        proposal_id: str,
        *,
        replacement_proposal_id: str,
        actor: str,
        reason: str,
    ) -> dict[str, Any]:
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT status FROM proposals WHERE proposal_id=?",
                (proposal_id,),
            ).fetchone()
            if row is None:
                raise WikiNotFoundError(f"Wiki proposal not found: {proposal_id}")
            if str(row["status"]) != "pending_review":
                raise WikiConflictError(f"proposal is not pending: {row['status']}")
            replacement = connection.execute(
                "SELECT proposal_id FROM proposals WHERE proposal_id=?",
                (replacement_proposal_id,),
            ).fetchone()
            if replacement is None:
                raise WikiNotFoundError(
                    f"Replacement Wiki proposal not found: {replacement_proposal_id}"
                )
            now = utc_now()
            connection.execute(
                "UPDATE proposals SET status='superseded',superseded_by=?,reviewed_by=?,"
                "review_comment=?,reviewed_at=?,updated_at=? WHERE proposal_id=?",
                (replacement_proposal_id, actor, reason, now, now, proposal_id),
            )
            self._event(
                connection,
                "proposal_superseded",
                actor,
                proposal_id=proposal_id,
                payload={
                    "replacement_proposal_id": replacement_proposal_id,
                    "reason": reason,
                },
            )
        proposal = self.get_proposal(proposal_id)
        self._materialize_proposal(proposal)
        return proposal

    def reject_proposal(self, proposal_id: str, *, actor: str, reason: str) -> dict[str, Any]:
        with self._transaction() as connection:
            row = connection.execute("SELECT status FROM proposals WHERE proposal_id=?", (proposal_id,)).fetchone()
            if row is None:
                raise WikiNotFoundError(f"Wiki proposal not found: {proposal_id}")
            if str(row["status"]) != "pending_review":
                raise WikiConflictError(f"proposal is not pending: {row['status']}")
            now = utc_now()
            connection.execute(
                "UPDATE proposals SET status='rejected',reviewed_by=?,review_comment=?,reviewed_at=?,updated_at=? "
                "WHERE proposal_id=?",
                (actor, reason, now, now, proposal_id),
            )
            self._event(
                connection,
                "proposal_rejected",
                actor,
                proposal_id=proposal_id,
                payload={"reason": reason},
            )
        proposal = self.get_proposal(proposal_id)
        self._materialize_proposal(proposal)
        return proposal

    def claim_evidence(self, claim_id: str, *, expand_source: bool = True) -> dict[str, Any]:
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT c.*,p.page_type,p.status AS page_status FROM claims c JOIN pages p USING(page_id) "
                "WHERE c.claim_id=?", (claim_id,)
            ).fetchone()
            link_rows = connection.execute(
                "SELECT * FROM claim_evidence WHERE claim_id=? ORDER BY evidence_id",
                (claim_id,),
            ).fetchall()
        finally:
            connection.close()
        if row is None:
            raise WikiNotFoundError(f"Wiki claim not found: {claim_id}")
        claim = self._row_claim(row)
        links = [dict(item) for item in link_rows]
        if not links:
            links = [
                {
                    "claim_id": claim_id,
                    "evidence_id": evidence_id,
                    "relation": "supports",
                    "support_strength": 1.0,
                    "note": "",
                    "source_hash": "",
                    "verified_at": "",
                }
                for evidence_id in claim["evidence_ids"]
            ]
        claim["evidence_links"] = links
        link_by_id = {str(link["evidence_id"]): link for link in links}
        requested_evidence_ids = list(
            dict.fromkeys(
                str(link.get("evidence_id") or "").strip()
                for link in links
                if str(link.get("evidence_id") or "").strip()
            )
        )
        from tcode_agent.evidence import EvidenceStore

        records = EvidenceStore.get_many(requested_evidence_ids, workdir=str(self.workdir))
        from . import review_sources
        pool = review_sources.contexts(records, self.workdir) if expand_source or (
            claim.get("scope") or {}).get("review_source") else records
        claim, = provenance.annotate([claim], self.workdir, records=records, pool=pool)
        assessment = {k: claim[k] for k in ("evidence_state", "effective_support_status", "missing_evidence_ids",
            "inactive_evidence_ids", "changed_evidence_ids", "supporting_evidence_ids", "opposing_evidence_ids")}
        evidence = []
        for eid in requested_evidence_ids:
            if eid not in records:
                continue
            record = records[eid].to_dict()
            link = link_by_id[eid]
            record["wiki_relation"] = link.get("relation", "supports")
            record["wiki_support_strength"] = link.get("support_strength", 1.0)
            record["wiki_note"] = link.get("note", "")
            record["wiki_source_changed"] = eid in assessment["changed_evidence_ids"]
            if expand_source:
                review_sources.preview(record, records[eid], claim, pool)
            else:
                record["wiki_anchor"] = provenance.locate(claim, records[eid])
            evidence.append(record)
        return {"claim": claim, "links": links, "requested_evidence_ids": requested_evidence_ids,
                "evidence": evidence, **assessment}

    def evidence_records(self, evidence_ids: Any, *, limit: int | None = None, preview_scope=None) -> list[dict[str, Any]]:
        from tcode_agent.evidence import EvidenceStore

        identifiers = _strings(evidence_ids)
        if limit is not None:
            identifiers = identifiers[:max(1, int(limit))]
        records = EvidenceStore.get_many(identifiers, workdir=self.workdir.as_posix())
        from . import review_sources
        pool = review_sources.contexts(records, self.workdir) if preview_scope else records
        result = []
        for eid in identifiers:
            if eid not in records:
                continue
            record = records[eid]
            item = record.to_dict()
            if preview_scope:
                review_sources.preview(item, record, {"scope": preview_scope}, pool)
            result.append(item)
        return result

    def stats(self) -> dict[str, Any]:
        connection = self._connect()
        try:
            page_count = int(connection.execute("SELECT COUNT(*) FROM pages").fetchone()[0])
            active_count = int(
                connection.execute("SELECT COUNT(*) FROM pages WHERE status!='archived'").fetchone()[0]
            )
            claim_count = int(connection.execute("SELECT COUNT(*) FROM claims").fetchone()[0])
            pending_count = int(
                connection.execute("SELECT COUNT(*) FROM proposals WHERE status='pending_review'").fetchone()[0]
            )
            active_job_count = int(
                connection.execute(
                    "SELECT COUNT(*) FROM jobs WHERE status IN ('queued','running')"
                ).fetchone()[0]
            )
            type_rows = connection.execute(
                "SELECT page_type,COUNT(*) AS count FROM pages WHERE status!='archived' GROUP BY page_type"
            ).fetchall()
            return {
                "enabled": True,
                "schema_version": self.SCHEMA_VERSION,
                "page_count": page_count,
                "active_page_count": active_count,
                "archived_page_count": page_count - active_count,
                "claim_count": claim_count,
                "pending_proposal_count": pending_count,
                "active_job_count": active_job_count,
                "page_types": {row["page_type"]: int(row["count"]) for row in type_rows},
                "fts_available": self._fts_available,
                "vector": self.vector_status(),
            }
        finally:
            connection.close()

    def stats_for_scope(
        self,
        *,
        allowed_page_ids: Iterable[str] | None,
        allowed_page_types: Iterable[str] | None,
    ) -> dict[str, Any]:
        scope, values = self._page_scope_condition(
            allowed_page_ids,
            allowed_page_types,
            alias="p",
        )
        scope = scope or "0"
        connection = self._connect()
        try:
            page_count = int(
                connection.execute(f"SELECT COUNT(*) FROM pages p WHERE {scope}", values).fetchone()[0]
            )
            active_count = int(
                connection.execute(
                    f"SELECT COUNT(*) FROM pages p WHERE ({scope}) AND p.status!='archived'",
                    values,
                ).fetchone()[0]
            )
            claim_count = int(
                connection.execute(
                    f"SELECT COUNT(*) FROM claims c JOIN pages p ON p.page_id=c.page_id WHERE {scope}",
                    values,
                ).fetchone()[0]
            )
            type_rows = connection.execute(
                f"""
                SELECT p.page_type,COUNT(*) AS count FROM pages p
                WHERE ({scope}) AND p.status!='archived' GROUP BY p.page_type
                """,
                values,
            ).fetchall()
            return {
                "enabled": True,
                "schema_version": self.SCHEMA_VERSION,
                "page_count": page_count,
                "active_page_count": active_count,
                "archived_page_count": page_count - active_count,
                "claim_count": claim_count,
                "pending_proposal_count": 0,
                "active_job_count": 0,
                "page_types": {row["page_type"]: int(row["count"]) for row in type_rows},
                "fts_available": self._fts_available,
                "vector": self.vector_status(),
                "read_only": True,
            }
        finally:
            connection.close()

    def allowed_evidence_ids(
        self,
        *,
        allowed_page_ids: Iterable[str] | None,
        allowed_page_types: Iterable[str] | None,
    ) -> set[str]:
        scope, values = self._page_scope_condition(
            allowed_page_ids,
            allowed_page_types,
            alias="p",
        )
        if not scope:
            return set()
        connection = self._connect()
        try:
            rows = connection.execute(
                f"""
                SELECT DISTINCT d.dependency_id AS evidence_id
                FROM dependencies d JOIN pages p ON p.page_id=d.page_id
                WHERE d.dependency_type='evidence' AND p.status!='archived' AND ({scope})
                UNION
                SELECT DISTINCT ce.evidence_id AS evidence_id
                FROM claim_evidence ce
                JOIN claims c ON c.claim_id=ce.claim_id
                JOIN pages p ON p.page_id=c.page_id
                WHERE p.status!='archived' AND ({scope})
                """,
                [*values, *values],
            ).fetchall()
            return {str(row["evidence_id"]) for row in rows if str(row["evidence_id"] or "")}
        finally:
            connection.close()

    def list_entity_types_for_scope(
        self,
        *,
        allowed_page_ids: Iterable[str] | None,
        allowed_page_types: Iterable[str] | None,
    ) -> dict[str, Any]:
        scope, values = self._page_scope_condition(
            allowed_page_ids,
            allowed_page_types,
            alias="p",
        )
        if not scope:
            return {"count": 0, "types": []}
        connection = self._connect()
        try:
            page_type_rows = connection.execute(
                f"SELECT DISTINCT p.page_type FROM pages p WHERE {scope}", values
            ).fetchall()
            type_ids = sorted(
                {str(row["page_type"]) for row in page_type_rows}
                | {str(item) for item in (allowed_page_types or []) if str(item)}
            )
            if not type_ids:
                return {"count": 0, "types": []}
            rows = connection.execute(
                "SELECT type_id,display_name,parent_type,status,schema_json,created_at,updated_at "
                f"FROM entity_types WHERE status='approved' AND type_id IN ({','.join('?' for _ in type_ids)}) "
                "ORDER BY type_id",
                type_ids,
            ).fetchall()
        finally:
            connection.close()
        types: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["schema"] = _loads(item.pop("schema_json", "{}"), {})
            types.append(item)
        return {"count": len(types), "types": types}

    @staticmethod
    def _deletion_pages(connection, type_id, page_id=None):
        # Only read versions, not the page bodies. Notes and drafts are versioned
        # independently from page content and are also lost on a hard delete.
        return [dict(row) for row in connection.execute(
            """SELECT p.page_id,p.revision,p.status,p.content_hash,
                      COALESCE(n.revision,0) AS notes_revision,
                      (SELECT json_group_array(json_array(actor,revision,updated_at))
                       FROM (SELECT actor,revision,updated_at FROM note_drafts
                             WHERE page_id=p.page_id ORDER BY actor)) AS drafts
               FROM pages p LEFT JOIN page_user_notes n ON n.page_id=p.page_id
               WHERE p.page_type=?""" + (" AND p.page_id=?" if page_id else "")
            + " ORDER BY p.page_id LIMIT 501", (type_id, page_id) if page_id else (type_id,),
        )]

    @staticmethod
    def _deletion_token(row, pages):
        return _digest([row["type_id"], row["status"], row["updated_at"], row["schema_json"], pages])

    def prepare_type_deletion(self, type_id, *, actor, delete_pages, confirmation, delete_token):
        """Freeze the confirmed set before modifying any page or grant."""
        with self._transaction() as connection:
            row = connection.execute("SELECT * FROM entity_types WHERE type_id=?", (type_id,)).fetchone()
            if row is None:
                raise WikiNotFoundError("实体类型不存在")
            pages = self._deletion_pages(connection, type_id)
            if len(pages) > 500:
                raise WikiConflictError("单次最多级联删除 500 个页面，请分批处理")
            if pages and not delete_pages:
                raise WikiConflictError(f"该类型仍有 {len(pages)} 个页面，请确认连同页面一起删除")
            if confirmation != type_id:
                raise WikiValidationError("请输入完整类型 ID 以确认删除")
            if delete_token != self._deletion_token(row, pages):
                raise WikiConflictError("类型、页面或笔记已变化，请刷新后重新确认删除")
            if pages and row["status"] == "approved":
                self._set_type_status(connection, row, "disabled", actor, "")
                row = connection.execute("SELECT updated_at FROM entity_types WHERE type_id=?", (type_id,)).fetchone()
            return pages, row["updated_at"]

    def list_entity_types(self, include_all: bool = False) -> dict[str, Any]:
        from .entity_extraction import effective_extraction

        connection = self._connect()
        try:
            connection.execute("BEGIN")
            rows = connection.execute(
                "SELECT e.type_id,e.display_name,e.parent_type,e.status,e.schema_json,"
                "e.created_at,e.updated_at,"
                "(SELECT COUNT(*) FROM pages p WHERE p.page_type=e.type_id) AS page_count "
                "FROM entity_types e "
                + ("" if include_all else "WHERE e.status='approved' ")
                + "ORDER BY e.type_id"
            ).fetchall()
            types = [dict(row) for row in rows]
            if include_all:
                for item in types:
                    if item["page_count"] <= 500:
                        pages = self._deletion_pages(connection, item["type_id"]) if item["page_count"] else []
                        item["delete_token"] = self._deletion_token(item, pages)
        finally:
            connection.close()
        for item in types:
            item["schema"] = _loads(item.pop("schema_json", "{}"), {})
            if item["status"] == "approved" and "extraction" not in item["schema"]:
                rule = effective_extraction(item)
                if rule:
                    item["schema"]["extraction"] = rule
        return {"count": len(types), "types": types}

    def save_entity_type(self, type_id: str, display_name: str, *, actor: str) -> dict[str, Any]:
        if not ENTITY_TYPE_ID_RE.fullmatch(type_id):
            raise WikiValidationError("类型 ID 只能包含字母、数字、下划线、连字符或中文，且须以字母或中文开头，最多 64 字符")
        if not display_name.strip() or len(display_name) > 100:
            raise WikiValidationError("请输入 1–100 字符的类型名称")
        connection = self._connect()
        try:
            with connection:
                if connection.execute("SELECT 1 FROM entity_types WHERE type_id=?", (type_id,)).fetchone():
                    raise WikiConflictError("该类型 ID 已存在")
                # An earlier type-wide share may still refer to an automatically
                # retired ID. Never let it silently apply to a new custom type.
                retired = connection.execute("SELECT value FROM meta WHERE key='entity_types_seven_defaults'").fetchone()
                if retired and type_id in _loads(retired[0], []):
                    raise WikiConflictError("该旧版类型 ID 已退役，请使用新的类型 ID")
                now = utc_now()
                connection.execute("INSERT INTO entity_types VALUES(?,?,?,'pending',?,?,?)",
                                   (type_id, display_name.strip(), "", _json({"requested_by": actor}), now, now))
                self._event(connection, "entity_type_requested", actor, payload={"type_id": type_id})
        finally:
            connection.close()
        return self.list_entity_types(include_all=True)

    def save_entity_extraction(self, type_id: str, rule: dict, *, actor: str) -> dict[str, Any]:
        if not isinstance(rule, dict):
            raise WikiValidationError("抽取规则格式无效")
        description = rule.get("description", "")
        fields = rule.get("fields", [])
        relations = rule.get("relations", [])
        enabled = rule.get("enabled", False)
        standalone = rule.get("standalone", True)
        if (
            type(enabled) is not bool or type(standalone) is not bool
            or not isinstance(description, str) or len(description) > 1500
            or not isinstance(fields, list) or len(fields) > 16
            or not isinstance(relations, list) or len(relations) > 8
        ):
            raise WikiValidationError("请输入有效的说明、最多 16 个字段和 8 条关系")
        normalized_fields, seen = [], set()
        for field in fields:
            item = {"name": field, "type": "text"} if isinstance(field, str) else dict(field or {})
            name = str(item.get("name") or "").strip()
            kind = str(item.get("type") or "text").strip()
            unit = str(item.get("unit") or "").strip()
            if not name or len(name) > 48 or kind not in ENTITY_FIELD_TYPES or len(unit) > 24:
                raise WikiValidationError("字段需要名称，类型须为文本、数值、整数、布尔或术语")
            if name in seen:
                raise WikiValidationError(f"字段重复：{name}")
            seen.add(name)
            normalized_fields.append({
                "name": name, "type": kind, "unit": unit,
                "required": bool(item.get("required", False)),
                **({"description": str(item["description"])[:200]} if item.get("description") else {}),
            })
        normalized_relations, seen_relations = [], set()
        for relation in relations:
            if isinstance(relation, str) and "|" in relation:
                predicate, target_type = relation.split("|", 1)
                relation = {"predicate": predicate, "target_type": target_type}
            item = dict(relation or {}) if isinstance(relation, dict) else {}
            predicate = str(item.get("predicate") or "").strip()
            target_type = str(item.get("target_type") or "").strip()
            if not predicate or len(predicate) > 32 or not ENTITY_TYPE_ID_RE.fullmatch(target_type):
                raise WikiValidationError("关系需要谓语和目标类型 ID")
            if (predicate, target_type) in seen_relations:
                continue
            seen_relations.add((predicate, target_type))
            normalized_relations.append({"predicate": predicate, "target_type": target_type})
        if enabled and not description.strip():
            raise WikiValidationError("启用抽取前请填写识别说明")
        extraction = {
            "enabled": enabled, "standalone": standalone, "description": description.strip(),
            "fields": normalized_fields, "relations": normalized_relations,
        }
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT schema_json,status FROM entity_types WHERE type_id=?", (type_id,),
            ).fetchone()
            if row is None:
                raise WikiNotFoundError("类型不存在")
            if enabled and row["status"] != "approved":
                raise WikiValidationError("只有已批准的类型可以启用抽取")
            for relation in normalized_relations:
                target = connection.execute(
                    "SELECT status FROM entity_types WHERE type_id=?",
                    (relation["target_type"],),
                ).fetchone()
                if target is None or target["status"] != "approved":
                    raise WikiValidationError(
                        f"关系目标类型 {relation['target_type']} 未启用，请先启用该类型"
                    )
            metadata = _loads(row["schema_json"], {})
            if "identity" in rule:
                from tcode_agent.evidence.entity_profiles import validate_identity
                try:
                    extraction["identity"] = validate_identity(rule["identity"])
                except ValueError as exc:
                    raise WikiValidationError(str(exc)) from exc
            elif "identity" in (metadata.get("extraction") or {}):
                extraction["identity"] = metadata["extraction"]["identity"]
            metadata["extraction"] = extraction
            connection.execute(
                "UPDATE entity_types SET schema_json=?,updated_at=? WHERE type_id=?",
                (_json(metadata), utc_now(), type_id),
            )
            self._event(connection, "entity_extraction_configured", actor, payload={"type_id": type_id})
        return self.list_entity_types(include_all=True)

    def _set_type_status(self, connection, row, status, actor, reason):
        metadata = _loads(row["schema_json"], {})
        metadata.update(reviewed_by=actor, review_reason=reason[:1000])
        connection.execute("UPDATE entity_types SET status=?,schema_json=?,updated_at=? WHERE type_id=?",
                           (status, _json(metadata), utc_now(), row["type_id"]))
        self._event(connection, "entity_type_reviewed", actor, payload={
            "type_id": row["type_id"], "status": status, "reason": reason[:1000],
        })

    def review_entity_type(self, type_id: str, status: str, *, actor: str, reason: str = "", expected_status: str) -> dict[str, Any]:
        transitions = {"pending": {"approved", "rejected"}, "approved": {"disabled"}, "disabled": {"approved"}, "rejected": {"pending"}}
        if status not in transitions.get(expected_status, set()):
            raise WikiValidationError("不允许的类型状态变更")
        if status == "rejected" and not reason.strip():
            raise WikiValidationError("驳回原因必填")
        with self._transaction() as connection:
            row = connection.execute("SELECT * FROM entity_types WHERE type_id=?", (type_id,)).fetchone()
            if row is None:
                raise WikiNotFoundError("类型不存在")
            if row["status"] != expected_status:
                raise WikiConflictError("类型状态已变化，请刷新")
            self._set_type_status(connection, row, status, actor, reason)
        return self.list_entity_types(include_all=True)

    def entity_background_enabled(self) -> bool:
        return self._meta_value("entity_background_enabled", "0") == "1"

    def set_entity_background_enabled(self, enabled: bool, *, actor: str) -> bool:
        with self._transaction() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO meta(key,value) VALUES('entity_background_enabled', ?)",
                ("1" if enabled else "0",),
            )
            self._event(
                connection, "entity_background_configured", actor,
                payload={"enabled": bool(enabled)},
            )
        return self.entity_background_enabled()

    def delete_entity_type(
        self, type_id: str, *, actor: str, expected_updated_at: str | None = None,
    ) -> dict[str, Any]:
        """Hard-delete any entity type that has no pages."""
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT updated_at FROM entity_types WHERE type_id=?", (type_id,),
            ).fetchone()
            if row is None:
                raise WikiNotFoundError("类型不存在")
            if expected_updated_at is not None and row["updated_at"] != expected_updated_at:
                raise WikiConflictError("删除期间类型已变化，请刷新后重新确认")
            page_count = int(connection.execute(
                "SELECT COUNT(*) FROM pages WHERE page_type=?", (type_id,),
            ).fetchone()[0])
            if page_count:
                raise WikiConflictError(
                    f"该类型仍有 {page_count} 个页面，不能删除类型；请先归档并永久删除这些页面"
                )
            connection.execute("DELETE FROM entity_types WHERE type_id=?", (type_id,))
            self._event(connection, "entity_type_deleted", actor, payload={"type_id": type_id})
        return self.list_entity_types(include_all=True)

    def note_draft(self, page_id: str, *, actor: str, content: str | None = None, base_revision: int = 0, expected_revision: int = 0, delete: bool = False) -> dict[str, Any]:
        self.get_page(page_id)
        connection = self._connect()
        try:
            with connection:
                if content is not None or delete:
                    connection.execute("BEGIN IMMEDIATE")
                row = connection.execute("SELECT * FROM note_drafts WHERE page_id=? AND actor=?", (page_id, actor)).fetchone()
                if content is not None or delete:
                    if (row["revision"] if row else 0) != expected_revision:
                        raise WikiConflictError("草稿已被另一个窗口修改，请重新打开笔记")
                    if delete:
                        connection.execute("DELETE FROM note_drafts WHERE page_id=? AND actor=?", (page_id, actor))
                        return {"draft": None}
                    if len(content) > 200000:
                        raise WikiValidationError("草稿超过 200000 字符")
                    connection.execute("INSERT OR REPLACE INTO note_drafts VALUES(?,?,?,?,?,?)",
                                       (page_id, actor, content, base_revision, expected_revision + 1, utc_now()))
                    row = connection.execute("SELECT * FROM note_drafts WHERE page_id=? AND actor=?", (page_id, actor)).fetchone()
                return {"draft": dict(row) if row else None}
        finally:
            connection.close()

    def vector_status(self) -> dict[str, Any]:
        if self.local_search_only:
            return {"enabled": False, "available": False, "dirty": True}
        state = self.vector_index.state()
        dirty = (
            self._meta_value("vector_index_dirty", "1") == "1"
            or self.vector_index.requires_rebuild()
        )
        return {
            "enabled": self.vector_search_enabled,
            "available": self.vector_index.available(),
            "dirty": dirty,
            "min_pages": self.vector_index_min_pages,
            "weight": self.vector_search_weight,
            "state": state,
        }

    def rebuild_vector_index(self, *, force: bool = False, force_embeddings: bool = False) -> dict[str, Any]:
        if not self.vector_search_enabled:
            return {"status": "disabled", "count": 0}
        status = self.vector_status()
        if not force and not force_embeddings and not status["dirty"] and status["state"].get("status") == "ready":
            return {**status["state"], "reused": True}
        try:
            generation = int(self._meta_value("vector_index_generation", "0") or 0)
        except Exception:
            generation = 0
        connection = self._connect()
        try:
            rows = connection.execute(
                "SELECT * FROM pages WHERE status!='archived' ORDER BY page_id"
            ).fetchall()
            if len(rows) < self.vector_index_min_pages:
                result = {
                    "status": "below_threshold",
                    "count": len(rows),
                    "min_pages": self.vector_index_min_pages,
                    "built_at": utc_now(),
                }
                self.vector_index.write_state(result)
                result["clean"] = self._mark_vector_clean_if_generation(generation)
                return result
            items: list[dict[str, Any]] = []
            for row in rows:
                page = self._row_page(row) or {}
                claims = self._claims_for(connection, str(page.get("page_id") or ""))
                search_text = "\n".join(
                    [
                        str(page.get("title") or ""),
                        " ".join(page.get("aliases") or []),
                        str(page.get("summary") or ""),
                        str(page.get("content") or ""),
                        *[str(claim.get("statement") or "") for claim in claims],
                    ]
                )
                items.append(
                    {
                        "page_id": page["page_id"],
                        "title": page.get("title"),
                        "revision": page.get("revision"),
                        "content_hash": page.get("content_hash"),
                        "search_text": search_text,
                    }
                )
        finally:
            connection.close()
        result = self.vector_index.rebuild(items, force_embeddings=True) if force_embeddings else self.vector_index.rebuild(items)
        if result.get("status") in {"ready", "empty"}:
            result["clean"] = self._mark_vector_clean_if_generation(generation)
            if result["clean"]:
                self._set_meta_value("vector_index_built_at", result.get("built_at") or utc_now())
        return result

    def _meta_value(self, key: str, default: str = "") -> str:
        connection = self._connect()
        try:
            row = connection.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            return str(row["value"] if row is not None else default)
        finally:
            connection.close()

    def _set_meta_value(self, key: str, value: Any) -> None:
        connection = self._connect()
        try:
            connection.execute(
                "INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
                (key, str(value)),
            )
        finally:
            connection.close()

    def reconcile_external_edits(
        self,
        *,
        actor: str,
        force: bool = False,
        dry_run: bool = False,
        max_pages: int = 2000,
        settle_seconds: float = 1.5,
    ) -> dict[str, Any]:
        started = time.time()
        last_epoch = float(self._meta_value("markdown_reconcile_epoch", "0") or 0)
        if not force and started - last_epoch < 2.0:
            return {
                "status": "throttled",
                "changed_count": 0,
                "changed_pages": [],
                "rejected_count": 0,
                "rejected_pages": [],
                "issues": [],
                "scanned_count": 0,
            }
        safe_limit = max(1, min(10_000, int(max_pages)))
        cursor = "" if force else self._meta_value("markdown_reconcile_cursor", "")
        connection = self._connect()
        try:
            rows = connection.execute(
                "SELECT * FROM pages WHERE page_id>? ORDER BY page_id LIMIT ?",
                (cursor, safe_limit),
            ).fetchall()
            if not rows and cursor:
                rows = connection.execute(
                    "SELECT * FROM pages ORDER BY page_id LIMIT ?",
                    (safe_limit,),
                ).fetchall()
        finally:
            connection.close()

        changed_pages: list[dict[str, Any]] = []
        rejected_pages: list[dict[str, Any]] = []
        issues: list[dict[str, Any]] = []
        baseline_count = 0
        latest_cursor = cursor
        for row in rows:
            page = self._row_page(row) or {}
            page_id = str(page.get("page_id") or "")
            latest_cursor = page_id
            markdown_path = Path(str(page.get("markdown_path") or ""))
            if not markdown_path.is_absolute():
                markdown_path = self.workdir / markdown_path
            if not markdown_path.is_file():
                issues.append(
                    {
                        "code": "markdown_missing",
                        "page_id": page_id,
                        "markdown_path": str(page.get("markdown_path") or ""),
                    }
                )
                continue
            try:
                stat = markdown_path.stat()
                text = markdown_path.read_text(encoding="utf-8")
            except Exception as exc:
                issues.append(
                    {
                        "code": "markdown_read_failed",
                        "page_id": page_id,
                        "error_type": type(exc).__name__,
                    }
                )
                continue
            file_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
            if file_hash == str(page.get("materialized_hash") or ""):
                continue
            if not force and time.time() - float(stat.st_mtime) < max(0.0, settle_seconds):
                issues.append({"code": "markdown_edit_settling", "page_id": page_id})
                continue
            try:
                current = self.get_page(page_id)
                candidate = parse_materialized_markdown(text, existing_page=current)
            except Exception as exc:
                issues.append(
                    {
                        "code": "markdown_parse_failed",
                        "page_id": page_id,
                        "error_type": type(exc).__name__,
                    }
                )
                continue
            if (
                not str(page.get("materialized_hash") or "")
                and semantic_projection(candidate) == semantic_projection(current)
            ):
                if not dry_run:
                    self._materialize_page(current)
                baseline_count += 1
                continue
            if semantic_projection(candidate) == semantic_projection(current):
                if not dry_run:
                    self._materialize_page(current)
                baseline_count += 1
                continue
            rejected = {
                "page_id": page_id,
                "title": current.get("title"),
                "revision": current.get("revision"),
                "dry_run": bool(dry_run),
            }
            rejected_pages.append(rejected)
            issues.append(
                {
                    "code": "machine_markdown_edit_rejected",
                    "page_id": page_id,
                    "message": "Agent-derived Wiki Markdown is read-only; edit user notes instead.",
                }
            )
            if not dry_run:
                latest_text = markdown_path.read_text(encoding="utf-8")
                if hashlib.sha256(latest_text.encode("utf-8")).hexdigest() != file_hash:
                    issues.append({"code": "markdown_changed_during_sync", "page_id": page_id})
                    continue
                self._materialize_page(current)
        if changed_pages and not dry_run:
            self._materialize_indexes()
        self._set_meta_value("markdown_reconcile_epoch", started)
        if latest_cursor:
            self._set_meta_value("markdown_reconcile_cursor", latest_cursor)
        return {
            "status": "ok" if not issues else "warning",
            "changed_count": len(changed_pages),
            "changed_pages": changed_pages,
            "rejected_count": len(rejected_pages),
            "rejected_pages": rejected_pages,
            "baseline_count": baseline_count,
            "issues": issues,
            "scanned_count": len(rows),
            "cursor": latest_cursor,
            "duration_ms": int((time.time() - started) * 1000),
        }

    def latest_topic_job(self, research_id: str):
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT job_id FROM jobs WHERE job_type='topic_synthesis' AND "
                "json_extract(payload_json,'$.research_id')=? ORDER BY rowid DESC LIMIT 1",
                (research_id,),
            ).fetchone()
        finally:
            connection.close()
        return self.get_job(row["job_id"]) if row else None

    def create_job(
        self,
        *,
        job_type: str,
        payload: dict[str, Any] | None = None,
        message: str = "",
        job_id: str | None = None,
    ) -> dict[str, Any]:
        job_id = job_id or f"wiki-job-{uuid.uuid4().hex[:16]}"
        now = utc_now()
        with self._transaction() as connection:
            connection.execute(
                "INSERT INTO jobs(job_id,job_type,status,progress,message,payload_json,result_json,"
                "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    job_id,
                    str(job_type or "wiki_job"),
                    "queued",
                    0.0,
                    str(message or ""),
                    _json(payload or {}),
                    _json({}),
                    now,
                    now,
                ),
            )
        return self.get_job(job_id)

    def cancel_compile(self, job_id):
        with self._transaction() as connection:
            changed = connection.execute(
                "UPDATE jobs SET status='cancelled',message='已取消论文抽取',updated_at=? "
                "WHERE job_id=? AND job_type='compile_document' AND status IN ('queued','running') AND progress<0.95",
                (utc_now(), job_id),
            ).rowcount
            if not changed:
                raise WikiValidationError("任务已结束或正在保存，无法取消")
        return self.get_job(job_id)

    def update_job(
        self,
        job_id: str,
        *,
        status: str,
        progress: float,
        message: str = "",
        result: dict[str, Any] | None = None,
        only_if_running: bool = False,
    ) -> dict[str, Any]:
        normalized_status = str(status or "").strip()
        if normalized_status not in {"queued", "running", "completed", "failed"}:
            raise WikiValidationError(f"unsupported Wiki job status: {normalized_status}")
        with self._transaction() as connection:
            current = connection.execute("SELECT status FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            if current is None:
                raise WikiNotFoundError(f"Wiki job not found: {job_id}")
            if current["status"] == "cancelled" or (only_if_running and current["status"] not in ("running", "queued")):
                return self.get_job(job_id)
            connection.execute(
                "UPDATE jobs SET status=?,progress=?,message=?,result_json=?,updated_at=? WHERE job_id=?",
                (
                    normalized_status,
                    max(0.0, min(1.0, float(progress))),
                    str(message or ""),
                    _json(result or {}),
                    utc_now(),
                    job_id,
                ),
            )
        return self.get_job(job_id)

    def get_job(self, job_id: str) -> dict[str, Any]:
        connection = self._connect()
        try:
            row = connection.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        finally:
            connection.close()
        if row is None:
            raise WikiNotFoundError(f"Wiki job not found: {job_id}")
        job = dict(row)
        job["payload"] = _loads(job.pop("payload_json", "{}"), {})
        job["result"] = _loads(job.pop("result_json", "{}"), {})
        return job

    def list_jobs(self, *, status: str = "", limit: int = 30, include_active_reviews: bool = False) -> dict[str, Any]:
        safe_limit = max(1, min(100, int(limit)))
        connection = self._connect()
        try:
            if status:
                rows = connection.execute(
                    "SELECT * FROM jobs WHERE status=? ORDER BY updated_at DESC LIMIT ?",
                    (status, safe_limit),
                ).fetchall()
            elif include_active_reviews:
                # A batch may be larger than the recent history window. Do not
                # make a long-running review disappear behind newer requests.
                rows = connection.execute(
                    "SELECT * FROM jobs WHERE job_id IN (SELECT job_id FROM jobs ORDER BY updated_at DESC LIMIT ?) "
                    "OR (job_type='wiki_review' AND status IN ('running','queued')) ORDER BY updated_at DESC",
                    (safe_limit,),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM jobs ORDER BY updated_at DESC LIMIT ?",
                    (safe_limit,),
                ).fetchall()
        finally:
            connection.close()
        jobs: list[dict[str, Any]] = []
        for row in rows:
            job = dict(row)
            job["payload"] = _loads(job.pop("payload_json", "{}"), {})
            job["result"] = _loads(job.pop("result_json", "{}"), {})
            jobs.append(job)
        return {"count": len(jobs), "jobs": jobs}

    def lint(self, *, persist: bool = True) -> dict[str, Any]:
        """检查 Wiki 的证据完整性、实体合法性与表格列语义一致性。"""

        issues: list[dict[str, Any]] = []
        from tcode_agent.evidence import EvidenceStore

        connection = self._connect()
        try:
            pages = [
                self._row_page(row) or {}
                for row in connection.execute("SELECT * FROM pages WHERE status!='archived'").fetchall()
            ]
            claims_by_page = {p["page_id"]: [] for p in pages}
            documents = {}
            for row in connection.execute("SELECT c.* FROM claims c JOIN pages p USING(page_id) "
                                          "WHERE p.status!='archived' ORDER BY c.page_id,c.position"):
                claims_by_page[row["page_id"]].append(self._row_claim(row))
            links_by_claim = self._evidence_links_for_claims(connection, [
                claim["claim_id"] for group in claims_by_page.values() for claim in group])
            for group in claims_by_page.values():
                for claim in group:
                    claim["evidence_links"] = links_by_claim.get(claim["claim_id"], [])
            evidence_map = EvidenceStore.get_many(
                [
                    str(link.get("evidence_id") or "")
                    for claims in claims_by_page.values()
                    for claim in claims
                    for link in claim.get("evidence_links") or []
                    if str(link.get("evidence_id") or "")
                ],
                workdir=self.workdir.as_posix(),
            )
            from . import review_sources
            pool = review_sources.contexts(evidence_map, self.workdir) if any(
                (c.get("scope") or {}).get("review_source") for group in claims_by_page.values() for c in group
            ) else evidence_map
            for page in pages:
                claims = claims_by_page[str(page["page_id"])]
                comparisons = []
                for claim in claims:
                    live = provenance.assess(claim, evidence_map, pool=pool)
                    item = {"page_id": page["page_id"], "claim_id": claim["claim_id"]}
                    scope = claim.get("scope") or {}
                    if scope.get("attribution_pending"):
                        issues.append({**item, "severity": "warning", "code": "attribution_pending"})
                    issue = measurements.current_issue(claim, evidence_map)
                    if issue:
                        issues.append({**item, "severity": "warning", "code": "verification_issue", "reason": issue})
                    if live["opposing_evidence_ids"]:
                        issues.append({**item, "severity": "warning", "code": "opposing_evidence"})
                    comparisons.append({**claim, **live, "evidence_warnings": []})
                provenance.compare_measurements(comparisons)
                for item in comparisons:
                    if item.get("compare_claim_ids"):
                        issues.append({"page_id": page["page_id"], "claim_id": item["claim_id"],
                                       "severity": "warning", "code": "cross_paper_difference",
                                       "compare_claim_ids": item["compare_claim_ids"]})
                page_text = "\n".join(
                    str(page.get(key) or "")
                    for key in ("title", "summary", "content", "canonical_key")
                )
                if contains_pdf_control_code(page_text):
                    issues.append(
                        {
                            "severity": "error",
                            "code": "pdf_control_code_leak",
                            "page_id": page["page_id"],
                        }
                    )
                if (
                    str(page.get("page_type") or "").strip().lower() == "mutation"
                    and not find_valid_mutations(str(page.get("title") or ""))
                ):
                    issues.append(
                        {
                            "severity": "error",
                            "code": "invalid_mutation_entity",
                            "page_id": page["page_id"],
                        }
                    )
                if not claims and not str(page.get("content") or "").strip():
                    issues.append(
                        {"severity": "warning", "code": "empty_page", "page_id": page["page_id"]}
                    )
                for claim in claims:
                    claim_scope = dict(claim.get("scope") or {})
                    claim_fact_type = str(
                        claim_scope.get("fact_type") or ""
                    ).strip().lower()
                    if contains_pdf_control_code(str(claim.get("statement") or "")):
                        issues.append(
                            {
                                "severity": "error",
                                "code": "pdf_control_code_leak",
                                "page_id": page["page_id"],
                                "claim_id": claim["claim_id"],
                            }
                        )
                    if (
                        claim_fact_type
                        in {"table_measurement", "kinetic_metric", "assay_result"}
                        and str(claim_scope.get("table_id") or "").strip()
                    ):
                        alignment_status = str(
                            claim_scope.get("table_alignment_status") or ""
                        ).strip().lower()
                        if alignment_status != "aligned":
                            issues.append(
                                {
                                    "severity": "error",
                                    "code": "unverified_table_alignment",
                                    "page_id": page["page_id"],
                                    "claim_id": claim["claim_id"],
                                }
                            )
                        expected_columns = _safe_int(
                            claim_scope.get("expected_column_count") or 0
                        )
                        actual_columns = _safe_int(
                            claim_scope.get("actual_column_count") or 0
                        )
                        if (
                            alignment_status == "aligned"
                            and expected_columns
                            and actual_columns
                            and expected_columns != actual_columns
                        ):
                            issues.append(
                                {
                                    "severity": "error",
                                    "code": "table_column_count_mismatch",
                                    "page_id": page["page_id"],
                                    "claim_id": claim["claim_id"],
                                }
                            )
                        fact_label = str(claim_scope.get("fact_label") or "").strip()
                        table_header = str(claim_scope.get("header") or "").strip()
                        if (
                            alignment_status == "aligned"
                            and fact_label
                            and table_header
                            and fact_label.casefold() != table_header.casefold()
                        ):
                            issues.append(
                                {
                                    "severity": "error",
                                    "code": "table_metric_label_mismatch",
                                    "page_id": page["page_id"],
                                    "claim_id": claim["claim_id"],
                                }
                            )
                    if claim_scope.get("source_kind") == "model_knowledge":
                        issues.append({"severity": "info", "code": "model_knowledge",
                                       "page_id": page["page_id"], "claim_id": claim["claim_id"]})
                    elif not claim["evidence_ids"] and claim["origin"] != "user_note":
                        issues.append(
                            {
                                "severity": "warning",
                                "code": "claim_without_evidence",
                                "page_id": page["page_id"],
                                "claim_id": claim["claim_id"],
                            }
                        )
                    links = list(claim.get("evidence_links") or [])
                    if links and all(link.get("relation") == "context_only" for link in links):
                        issues.append(
                            {
                                "severity": "info",
                                "code": "claim_without_supporting_evidence",
                                "page_id": page["page_id"],
                                "claim_id": claim["claim_id"],
                            }
                        )
                    for link in links:
                        evidence_id = str(link.get("evidence_id") or "")
                        record = evidence_map.get(evidence_id)
                        if record is None:
                            issues.append(
                                {
                                    "severity": "error",
                                    "code": "unknown_evidence_id",
                                    "page_id": page["page_id"],
                                    "claim_id": claim["claim_id"],
                                    "evidence_id": evidence_id,
                                    "relation": link.get("relation"),
                                }
                            )
                            continue
                        evidence_semantic_text = "\n".join(
                            [
                                str(record.content or ""),
                                json.dumps(record.metadata or {}, ensure_ascii=False),
                            ]
                        )
                        if contains_pdf_control_code(evidence_semantic_text):
                            issues.append(
                                {
                                    "severity": "error",
                                    "code": "evidence_pdf_control_code_leak",
                                    "page_id": page["page_id"],
                                    "claim_id": claim["claim_id"],
                                    "evidence_id": evidence_id,
                                }
                            )
                        paper_fact = dict((record.metadata or {}).get("paper_fact") or {})
                        paper_attributes = dict(paper_fact.get("attributes") or {})
                        paper_fact_type = str(
                            paper_fact.get("fact_type") or ""
                        ).strip().lower()
                        if (
                            paper_fact_type
                            in {"table_measurement", "kinetic_metric", "assay_result"}
                            and str(paper_attributes.get("table_id") or "").strip()
                            and str(
                                paper_attributes.get("table_alignment_status") or ""
                            ).strip().lower()
                            != "aligned"
                        ):
                            issues.append(
                                {
                                    "severity": "error",
                                    "code": "evidence_unverified_table_alignment",
                                    "page_id": page["page_id"],
                                    "claim_id": claim["claim_id"],
                                    "evidence_id": evidence_id,
                                }
                            )
                        anchor = provenance.locate(claim, record)
                        if anchor.get("issue"):
                            issues.append({"severity": "info" if anchor["issue"] == "imported_locator" else "warning",
                                           "code": anchor["issue"], "page_id": page["page_id"],
                                           "claim_id": claim["claim_id"], "evidence_id": evidence_id})
                        if record.status != "active":
                            issues.append(
                                {
                                    "severity": "error" if record.status == "retracted" else "warning",
                                    "code": f"claim_evidence_{record.status}",
                                    "page_id": page["page_id"],
                                    "claim_id": claim["claim_id"],
                                    "evidence_id": evidence_id,
                                }
                            )
                        if provenance.changed(link, record):
                            issues.append(
                                {
                                    "severity": "warning",
                                    "code": "claim_evidence_changed",
                                    "page_id": page["page_id"],
                                    "claim_id": claim["claim_id"],
                                    "evidence_id": evidence_id,
                                }
                            )
                for doc_id in page.get("source_doc_ids") or []:
                    if doc_id not in documents:
                        documents[doc_id] = self._library_document_exists(str(doc_id))
                    if not documents[doc_id]:
                        issues.append(
                            {
                                "severity": "error",
                                "code": "missing_source_document",
                                "page_id": page["page_id"],
                                "doc_id": doc_id,
                            }
                        )
            dependency_rows = connection.execute(
                "SELECT d.page_id,d.dependency_id FROM dependencies d "
                "LEFT JOIN pages p ON p.page_id=d.page_id WHERE p.page_id IS NULL"
            ).fetchall()
            for row in dependency_rows:
                issues.append(
                    {
                        "severity": "error",
                        "code": "orphan_dependency",
                        "page_id": row["page_id"],
                        "dependency_id": row["dependency_id"],
                    }
                )
        finally:
            connection.close()
        report = {
            "status": "error" if any(item["severity"] == "error" for item in issues) else "ok",
            "generated_at": utc_now(),
            "issue_count": sum(i["severity"] != "info" for i in issues),
            "counts": {s: sum(i["severity"] == s for i in issues) for s in ("info", "warning", "error")},
            "issues": issues,
        }
        if persist:
            _atomic_write(self.reports_root / "lint_report.json", _pretty_json(report))
        return report

    def _materialize_page(self, page: dict[str, Any]) -> None:
        claims = list(page.get("claims") or [])
        aliases = _json(page.get("aliases") or [])
        source_docs = _json(page.get("source_doc_ids") or [])
        evidence_ids = _json(page.get("evidence_ids") or [])
        lines = [
            "---",
            f"page_id: {page['page_id']}",
            f"page_type: {page['page_type']}",
            f"status: {page['status']}",
            f"revision: {page['revision']}",
            f"content_hash: {page['content_hash']}",
            f"summary: {_json(str(page.get('summary') or ''))}",
            f"aliases: {aliases}",
            f"source_doc_ids: {source_docs}",
            f"evidence_ids: {evidence_ids}",
            f"updated_at: {page['updated_at']}",
            "---",
            "",
            f"# {page['title']}",
            "",
            str(page.get("content") or "").strip(),
            "",
        ]
        lines.extend([CLAIMS_START, "", "## 结构化结论", ""])
        for claim in claims:
            markers = " ".join(f"[evidence:{item}]" for item in claim.get("evidence_ids", []))
            lines.append(
                f"- <!-- paper-wiki:claim:{claim['claim_id']} --> "
                f"`{claim['support_status']}` {claim['statement']}"
                + (f" {markers}" if markers else "")
            )
        lines.extend(["", CLAIMS_END, ""])
        markdown_path = Path(page["markdown_path"])
        if not markdown_path.is_absolute():
            markdown_path = self.workdir / markdown_path
        materialized = "\n".join(lines).rstrip() + "\n"
        _atomic_write(markdown_path, materialized)
        materialized_hash = hashlib.sha256(materialized.encode("utf-8")).hexdigest()
        materialized_at = utc_now()
        connection = self._connect()
        try:
            connection.execute(
                "UPDATE pages SET materialized_hash=?,materialized_at=? "
                "WHERE page_id=? AND revision=?",
                (materialized_hash, materialized_at, page["page_id"], int(page["revision"])),
            )
        finally:
            connection.close()
        page["materialized_hash"] = materialized_hash
        page["materialized_at"] = materialized_at
        snapshot_path = self.revisions_root / page["page_id"] / f"revision-{page['revision']}.json"
        _atomic_write(snapshot_path, _pretty_json(page))

    def _materialize_proposal(self, proposal: dict[str, Any]) -> None:
        _atomic_write(
            self.proposals_root / f"{proposal['proposal_id']}.json",
            _pretty_json(proposal),
        )

    def _materialize_indexes(self) -> None:
        pages: list[dict[str, Any]] = []
        offset = 0
        while True:
            listed = self.list_pages(include_archived=False, limit=200, offset=offset)
            batch = list(listed.get("pages") or [])
            pages.extend(batch)
            offset += len(batch)
            if not batch or offset >= int(listed.get("total") or 0):
                break
        lines = ["# Paper Wiki Index", ""]
        by_type: dict[str, list[dict[str, Any]]] = {}
        for page in pages:
            by_type.setdefault(str(page.get("page_type") or DEFAULT_ENTITY_TYPE), []).append(page)
        for page_type in sorted(by_type):
            lines.extend([f"## {page_type}", ""])
            for page in sorted(by_type[page_type], key=lambda item: str(item.get("title") or "")):
                path = Path(page["markdown_path"])
                if not path.is_absolute():
                    path = self.workdir / path
                try:
                    relative = path.relative_to(self.exports_root.parent)
                except ValueError:
                    relative = path
                lines.append(
                    f"- [{page['title']}](../{relative.as_posix()}) · {page['status']} · r{page['revision']}"
                )
            lines.append("")
        _atomic_write(self.exports_root / "INDEX.md", "\n".join(lines).rstrip() + "\n")
        connection = self._connect()
        try:
            rows = connection.execute(
                "SELECT event_type,actor,page_id,proposal_id,payload_json,created_at "
                "FROM events ORDER BY created_at DESC LIMIT 500"
            ).fetchall()
        finally:
            connection.close()
        log_lines = ["# Paper Wiki Change Log", ""]
        for row in rows:
            target = row["page_id"] or row["proposal_id"] or "wiki"
            log_lines.append(f"- {row['created_at']} · {row['event_type']} · {target} · {row['actor']}")
        _atomic_write(self.exports_root / "LOG.md", "\n".join(log_lines).rstrip() + "\n")
