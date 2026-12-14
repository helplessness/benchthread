import asyncio
import json
import sqlite3
import threading
from contextlib import closing
from dataclasses import replace

import pytest

from tcode_agent.memory import document_index
from tcode_agent.memory.document_index import DocumentChunkIndex, DocumentSource
from tcode_agent.memory.vector_store import FaissVectorStore
from tcode_agent.research.chat_context import ResearchPackIndexScheduler
from tcode_agent.research.config import load_research_settings
from tcode_agent.research.pack_asset_store import ResearchPackAssetStore
from tcode_agent.research.read_service import ResearchReadService


OWNER = {"tenant_id": "tenant", "user_id": "alice", "workspace_id": "workspace"}
ASSET = "garden-layout"


def seed_pack(owner, workdir, settings):
    scopes = ("北园", "南园")
    with closing(ResearchPackAssetStore._connect(workdir, settings)) as db, db:
        ResearchPackAssetStore.insert_import_snapshot(
            db, **owner, asset_id=ASSET, pack_id="garden", pack_schema_version="2",
            title="花园", scope_mode="workspace_period", started_at="2026-01-01T00:00:00Z",
            ended_at="2026-01-02T00:00:00Z", source_research_ids=list(scopes),
            manifest={}, summary={}, lineage={}, source_digest="source", archive_sha256="archive",
            scopes=[{"source_research_id": scope} for scope in scopes],
            objects=[
                {"object_type": "finding", "source_object_id": scope,
                 "source_research_ids": [scope], "payload": {"title": "Trellis", "content": scope}}
                for scope in scopes
            ],
            parent_pack_ids=[], imported_at="2026-01-02T00:00:00Z",
        )
    ResearchPackAssetStore.append_overlay_object(
        ASSET, **owner, workdir=workdir, settings=settings, object_type="finding",
        object_key="trellis", local_object_id="local-note", payload={"content": "Trellis bench"},
        imported_scope_refs=[{"asset_id": ASSET, "source_research_id": "北园"}],
    )


@pytest.fixture
def pack(tmp_path, monkeypatch):
    monkeypatch.setattr(FaissVectorStore, "available", lambda: False)
    settings = replace(load_research_settings(), store_root="journal")
    workdir = str(tmp_path)
    seed_pack(OWNER, workdir, settings)
    return ResearchReadService(**OWNER, workdir=workdir, settings=settings)


def test_scoped_pack_search_preserves_both_layers_and_reuses_state(pack, monkeypatch):
    assert pack.get_pack_index_status(ASSET)["index"]["status"] == "missing"
    rebuilt = pack.rebuild_pack_index(ASSET)["index"]
    index = pack._pack_document_index(ASSET)
    before = index.state_path.read_bytes()
    assert before == (json.dumps(rebuilt, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()
    inode = index.state_path.stat().st_ino

    def reject_sync(*_args, **_kwargs):
        pytest.fail("unchanged layers must not rebuild")

    monkeypatch.setattr(DocumentChunkIndex, "sync_documents", reject_sync)
    for ready_only in (True, False):
        result = pack.search_pack(ASSET, "trellis", source_research_id=" 北园 ", ready_only=ready_only)
        assert not result["index_stale"]
        assert {(item["layer"], item["source_object_id"] or item["local_object_id"])
                for item in result["items"]} == {("parent", "北园"), ("overlay", "local-note")}
        assert result["index"] == rebuilt
    assert index.state_path.stat().st_ino == inode
    assert not (index.root / "chunks.sqlite3").exists()
    assert pack.search_pack(ASSET, "trellis", source_research_id="absent", ready_only=True)["items"] == []


def test_search_available_reads_legacy_combined_with_scope_filter(pack):
    index = pack._pack_document_index(ASSET)
    index.legacy_index.sync_documents([
        DocumentSource("legacy", "researchpack_object", "note", "Trellis", "Bench",
                       metadata={"source_research_ids": ["北园"], "source_object_id": "note"}),
        DocumentSource("foreign", "researchpack_object", "note-2", "Trellis", "Bench",
                       metadata={"source_research_ids": ["南园"]}),
    ])
    result = pack.search_pack(ASSET, "trellis", source_research_id="北园", ready_only=True)
    assert result["index"]["layout"] == "legacy-combined"
    assert [item["source_object_id"] for item in result["items"]] == ["note"]
    assert not index.state_path.exists()


def test_legacy_vector_hit_reuses_loaded_chunk_row(tmp_path, monkeypatch):
    index = DocumentChunkIndex(root=tmp_path / "index", workdir=tmp_path, collection_id="fixture",
                               vector_available=lambda: False)
    state = index.sync_documents([DocumentSource("old-key", "wiki", "page", "Trellis", "Bench")])
    assert index.state_path.read_text() == json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    monkeypatch.setattr(index, "_vector_candidates", lambda *_args, **_kw: (
        [("old-key", 0.7)], {"query_status": "ready"},
    ))
    row_reads = []
    lookup = index._chunk_rows

    def count_reads(chunk_ids):
        ids = list(chunk_ids)
        row_reads.append(ids)
        return lookup(ids)

    monkeypatch.setattr(index, "_chunk_rows", count_reads)
    result = index.search("irrelevant", lexical_weight=0, neighbor_window=0)
    assert row_reads == [["old-key"]]
    assert [(hit["document_id"], hit["vector_score"]) for hit in result["hits"]] == [("old-key", 0.7)]


def test_ready_index_open_uses_no_write_lock(tmp_path, monkeypatch):
    params = {"root": tmp_path / "index", "workdir": tmp_path, "collection_id": "fixture",
              "vector_available": lambda: False}
    ready = DocumentChunkIndex(**params)
    ready.sync_documents([DocumentSource("doc", "wiki", "page", "Trellis", "Bench")])
    connect = document_index.sqlite_connect

    def connect_without_wait(path, *, timeout):
        return connect(path, timeout=0)

    monkeypatch.setattr(document_index, "sqlite_connect", connect_without_wait)
    with closing(ready._connect()) as writer, closing(ready._connect()) as observer:
        version = observer.execute("PRAGMA data_version").fetchone()[0]
        writer.execute("BEGIN IMMEDIATE")
        reopened = DocumentChunkIndex(**params)
        assert [hit["document_id"] for hit in reopened.search("trellis")["hits"]] == ["doc"]
        writer.rollback()
        DocumentChunkIndex(**params)
        assert observer.execute("PRAGMA data_version").fetchone()[0] == version


def test_old_index_without_fts_keeps_lexical_results_and_recovers_metadata(tmp_path, monkeypatch):
    params = {"root": tmp_path / "index", "workdir": tmp_path, "collection_id": "fixture",
              "vector_available": lambda: False}
    original = DocumentChunkIndex(**params)
    original.sync_documents([DocumentSource("doc", "wiki", "page", "Trellis", "Bench")])
    with closing(original._connect()) as db, db:
        db.execute("DROP TABLE IF EXISTS chunk_fts")
        db.execute("DELETE FROM index_meta WHERE key='schema_version'")
    connect = document_index.sqlite_connect

    def connect_without_fts(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_authorizer(lambda op, *_args: sqlite3.SQLITE_DENY if op == sqlite3.SQLITE_CREATE_VTABLE else sqlite3.SQLITE_OK)
        return db

    monkeypatch.setattr(document_index, "sqlite_connect", connect_without_fts)
    reopened = DocumentChunkIndex(**params)
    assert not reopened._fts_available
    assert [hit["document_id"] for hit in reopened.search("trellis")["hits"]] == ["doc"]
    with closing(reopened._connect()) as db:
        assert db.execute("SELECT value FROM index_meta WHERE key='schema_version'").fetchone()[0] == str(reopened.SCHEMA_VERSION)


def test_pack_refresh_opens_and_builds_index_off_event_loop(pack, monkeypatch):
    loop_thread = threading.get_ident()
    connect = DocumentChunkIndex._connect
    connection_threads = []

    def track_thread(index):
        connection_threads.append(threading.get_ident())
        return connect(index)

    monkeypatch.setattr(DocumentChunkIndex, "_connect", track_thread)
    scheduler = ResearchPackIndexScheduler
    workdir = str(pack.workdir)
    args = {**OWNER, "asset_id": ASSET, "workdir": workdir, "settings": pack.settings}

    async def refresh():
        key = scheduler._key(workdir, OWNER, ASSET)
        assert scheduler.schedule(**args)
        assert not scheduler.schedule(**args)
        await asyncio.wait_for(scheduler._tasks[key], timeout=5)
        assert key not in scheduler._tasks

    asyncio.run(refresh())
    assert connection_threads and loop_thread not in connection_threads
    assert pack.get_pack_index_status(ASSET)["index"]["status"] == "ready"


def test_format_change_refreshes_full_text_hits_and_repairs_old_generation(tmp_path):
    params = {"root": tmp_path / "index", "workdir": tmp_path, "collection_id": "fixture",
              "vector_available": lambda: False}
    index = DocumentChunkIndex(**params)
    if not index._fts_available:
        pytest.skip("SQLite build lacks FTS5")
    source = DocumentSource("garden", "wiki", "page", "Garden", "# Trellis\n\nBench\n\n## Layout\n\nPond")
    index.sync_documents([source])
    with closing(index._connect()) as db:
        old_fts = [tuple(row) for row in db.execute("SELECT * FROM chunk_fts")]

    changed = index.sync_documents([replace(source, format="markdown")])
    assert changed["changed_document_count"] == 1
    hits = index.search("trellis")["hits"]
    assert len(hits) == 1 and hits[0]["heading_path"].startswith("Trellis")
    with closing(index._connect()) as db, db:
        rows = [tuple(row) for row in db.execute("SELECT * FROM chunk_fts")]
        assert len(rows) == 1 and rows != old_fts
        db.execute("DELETE FROM chunk_fts")
        db.executemany("INSERT INTO chunk_fts VALUES(?,?,?,?,?)", old_fts)
        db.execute("DELETE FROM index_meta WHERE key='fts_version'")

    repaired = DocumentChunkIndex(**params)
    assert repaired.search("trellis")["hits"] == hits
    with closing(repaired._connect()) as db:
        assert [tuple(row) for row in db.execute("SELECT * FROM chunk_fts")] == rows

    repaired._fts_available = False
    repaired.sync_documents([replace(source, format="markdown", title="Orchard")])
    reopened = DocumentChunkIndex(**params)
    assert [hit["title"] for hit in reopened.search("orchard")["hits"]] == ["Orchard"]
    with closing(reopened._connect()) as db:
        assert [row[0] for row in db.execute("SELECT title FROM chunk_fts")] == ["Orchard"]
    assert reopened.sync_documents([])["removed_document_count"] == 1
    with closing(reopened._connect()) as db:
        assert db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM chunk_fts").fetchone()[0] == 0


def test_document_sync_skips_unchanged_rows_and_keeps_reordered_vectors(tmp_path, monkeypatch):
    embedded = []

    def embed(texts, *, workdir):
        embedded.extend(texts)
        return [[1.0, 2.0] for _ in texts], "fixture"

    index = DocumentChunkIndex(root=tmp_path / "index", workdir=tmp_path, collection_id="fixture",
                               chunk_size=256, chunk_overlap=0, vector_available=lambda: True,
                               embedding_builder=embed)
    monkeypatch.setattr(index, "_rebuild_vector_store", lambda _: {"status": "unavailable"})
    first = "Trellis " + "a" * 190
    second = "Pond " + "b" * 190
    source = DocumentSource("garden", "wiki", "old", "Garden", f"{first}\n\n{second}")
    index.sync_documents([source])
    with closing(index._connect()) as db:
        version = db.execute("PRAGMA data_version").fetchone()[0]
        report = index.sync_documents([source])
        assert report["changed_document_count"] == report["embedded_chunk_count"] == 0
        assert db.execute("PRAGMA data_version").fetchone()[0] == version
        rows = db.execute("SELECT chunk_id,embedding_json FROM chunks ORDER BY ordinal").fetchall()
        before = [tuple(row) for row in rows]

    updated = replace(source, source_type="note", source_id="current", content=f"{second}\n\n{first}")
    report = index.sync_documents([updated])
    assert report["changed_document_count"] == 1 and report["embedded_chunk_count"] == 0
    with closing(index._connect()) as db:
        rows = db.execute("SELECT chunk_id,embedding_json FROM chunks ORDER BY ordinal").fetchall()
        assert [tuple(row) for row in rows] == before[::-1]
    hit, = index.search("trellis")["hits"]
    assert (hit["source_type"], hit["source_id"], hit["line_start"]) == ("note", "current", 3)
    assert len(embedded) == 2

    def embed_new_version(texts, *, workdir):
        return [[3.0, 4.0] for _ in texts], "fixture-new"

    monkeypatch.setattr(index, "embedding_builder", embed_new_version)
    report = index.sync_documents([updated], force_embeddings=True)
    assert report["changed_document_count"] == 0 and report["embedded_chunk_count"] == 2
    with closing(index._connect()) as db:
        values = db.execute("SELECT embedding_version,embedding_json FROM chunks").fetchall()
        assert {tuple(row) for row in values} == {("fixture-new", "[3.0,4.0]")}


def test_vector_rebuild_reads_ordered_batches_from_one_snapshot(tmp_path):
    index = DocumentChunkIndex(root=tmp_path / "index", workdir=tmp_path, collection_id="fixture",
                               vector_available=lambda: True)
    expected = [f"chunk-{i}" for i in range(259)]
    with closing(index._connect()) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute(
            "INSERT INTO documents(document_id,source_type,source_id,title,format,content_hash,updated_at) "
            "VALUES('garden','wiki','garden','Trellis','text','hash','fixture')"
        )
        db.executemany(
            "INSERT INTO chunks(chunk_id,document_id,ordinal,content,content_hash,line_start,line_end,"
            "byte_start,byte_end,embedding_json,embedding_version) VALUES(?, 'garden', ?, 'Trellis',"
            "'hash', 1, 1, 0, 7, ?, 'fixture')",
            ((identifier, ordinal, json.dumps([ordinal, 1]))
             for ordinal, identifier in reversed(list(enumerate(expected)))),
        )

    class BatchStore:
        def update(self, *, base_path, ids, changed_vectors, embedding_version):
            assert ids == expected and embedding_version == "fixture"
            assert changed_vectors == {"chunk-0": [0, 1]}
            with closing(index._connect()) as db, db:
                db.execute("UPDATE chunks SET embedding_json='[99,1]' WHERE chunk_id='chunk-0'")
            return "rebuild_required"

        def write_batches(self, *, base_path, count, batches, embedding_version):
            assert count == len(expected) and embedding_version == "fixture"
            offset = 0
            for ids, vectors, digests in batches:
                assert ids == expected[offset:offset + len(ids)]
                assert vectors == [[i, 1] for i in range(offset, offset + len(ids))]
                assert not digests and len(ids) <= 256
                offset += len(ids)
            assert offset == count

    index.vector_store = BatchStore()
    report = index._rebuild_vector_store({"chunk-0": ([0, 1], "fixture"), "foreign": ([1, 0], "fixture")})
    assert report == {"status": "ready", "count": len(expected), "embedding_version": "fixture",
                      "update_mode": "rebuilt"}

    class LegacyStore:
        def write(self, *, base_path, ids, vectors):
            assert ids == expected
            assert vectors == [[99, 1]] + [[i, 1] for i in range(1, len(expected))]

    index.vector_store = LegacyStore()
    assert index._rebuild_vector_store({}) == report
