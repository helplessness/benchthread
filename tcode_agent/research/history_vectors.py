"""Rerank already authorized Wiki originals from compatible, precomputed local chunks.

No global nearest-neighbour search, provider, synchronization or index rebuild.
Only signed-off page identities with the current revision may be looked up.
"""

from __future__ import annotations

import json
import math
import sqlite3
from contextlib import closing

from .. import desktop_scope
from .history_sources import _knowledge_path, normalize


def _vector(db, source, version):
    # Bound both cost and data access before retrieving any embeddings.
    revision = source.record.get("version")
    if not revision or source.locator.get("kind") != "wiki" or source.derived:
        return
    vectors = []
    for row in db.execute(
        """SELECT c.embedding_json,c.content,d.metadata_json FROM documents d
        JOIN chunks c USING(document_id) WHERE d.source_type='wiki_page' AND d.source_id=?
        AND d.revision=? AND c.embedding_version=? AND length(c.embedding_json)<160000
        ORDER BY c.ordinal LIMIT 8""",
        (source.locator["id"], str(revision), version),
    ):
        if (
            not source.record.get("origin")
            or json.loads(row[2]).get("content_hash") != source.record["origin"]
        ):
            return
        if not source.text or normalize(source.text) not in normalize(row[1]):
            continue
        values = json.loads(row[0])
        if (
            not isinstance(values, list)
            or not 2 <= len(values) <= 8192
            or not all(type(n) in (float, int) and math.isfinite(n) for n in values)
        ):
            return
        norm = math.hypot(*values)
        if not norm or not math.isfinite(norm):
            return
        vectors.append(tuple(v / norm for v in values))
    return vectors


def page_order(reader, sources):
    """Page-level maximum cosine from authorized chunks. Absence leaves lexical order unchanged."""
    pages = [s for s in sources if s.locator["kind"] == "wiki" and not s.derived]
    if len(pages) < 2 or "knowledge" not in reader.h["sources"] or len(pages) > 12:
        return sources
    root = _knowledge_path(reader.s, "wiki").parents[1] / "index"
    path = root / "page-chunks" / "chunks.sqlite3"
    try:
        meta = desktop_scope.checked(root / "pages.state.json")
        for suffix in ("", "-shm", "-wal", "-journal"):
            desktop_scope.checked(type(path)(str(path) + suffix))
        if not path.is_file() or not meta.is_file() or meta.stat().st_size > 65536:
            return sources
        state = json.loads(meta.read_text(encoding="utf-8"))
        version = state.get("embedding_version")
        if (
            not version
            or state.get("status") != "ready"
            or any(
                state.get("content_hashes", {}).get(p.locator["id"])
                != p.record.get("origin")
                for p in pages
            )
        ):
            return sources
        if any(type(path)(str(path) + s).exists() for s in ("-wal", "-journal")):
            return sources
        with closing(
            sqlite3.connect(
                path.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=0.1
            )
        ) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN")
            vectors = [_vector(db, src, version) for src in pages]
        if not all(vectors) or len({len(v) for group in vectors for v in group}) != 1:
            return sources
        scores = {pages[0].ident: 2.0}
        for page, chunks in zip(pages[1:], vectors[1:]):
            scores[page.ident] = max(
                math.fsum(u * v for u, v in zip(a, b))
                for a in vectors[0]
                for b in chunks
            )
        ranked = iter(sorted(pages, key=lambda s: (-scores[s.ident], s.essence)))
        return [next(ranked) if s.ident in scores else s for s in sources]
    except (
        ValueError,
        TypeError,
        OSError,
        sqlite3.Error,
        AttributeError,
        OverflowError,
        RuntimeError,
    ):
        return sources
