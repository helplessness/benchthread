import asyncio
import time

import pytest

from tcode_agent.evidence import EvidenceStore, build_evidence_record
from tcode_agent.evidence import maintenance, store
from tcode_agent.memory.embedding_provider import EmbeddingProvider
from tcode_agent.memory.vector_store import FaissVectorStore
from tcode_agent.tools.base import ToolContext
from tcode_agent.tools.builtin.evidence_graph import EvidenceGraphTool
from tcode_agent.tools.builtin.evidence_search import EvidenceSearchTool
from tcode_agent.tools.builtin.evidence_write import EvidenceWriteTool


@pytest.fixture(autouse=True)
def offline_evidence(monkeypatch):
    monkeypatch.setenv("TCODE_EVIDENCE_BACKGROUND_INDEX", "0")
    monkeypatch.setenv("TCODE_EVIDENCE_SEMANTIC_SEARCH", "0")
    monkeypatch.setattr(EmbeddingProvider, "is_enabled", lambda workdir: False)


def test_citation_fields_match_between_the_write_and_search_tools(tmp_path):
    context = ToolContext("session", "message", "build", None, extra={"workdir": str(tmp_path / "owner")})
    other = ToolContext("other", "message", "build", None, extra={"workdir": str(tmp_path / "other")})

    async def exercise():
        saved = await EvidenceWriteTool().execute({
            "title": "Transit fixture", "content": "Local rail evidence", "locator": "page 2",
            "metadata": {"internal": "private"}, "claims": ["Two stops"], "confidence": 0.75,
            "source_type": "paper", "source_id": "fixture",
        }, context)
        found = await EvidenceSearchTool().execute({"query": "Transit"}, context)
        assert not saved.error and not found.error
        assert found.metadata["items"] == [saved.metadata]
        assert set(saved.metadata) == {
            "evidence_id", "citation_marker", "kind", "title", "source_type", "source_id", "source_path",
            "locator", "claims", "entities", "tags", "confidence", "workflow_run_id", "stage_id",
        }
        assert saved.metadata["citation_marker"] in found.output
        missing = await EvidenceSearchTool().execute({"query": "Transit"}, other)
        assert missing.metadata["count"] == 0 and missing.metadata["items"] == []
        graph = await EvidenceGraphTool().execute({"query": "evidence", "limit": 1, "persist": False}, context)
        assert not graph.error and graph.metadata["node_count"] > 0 and graph.metadata["edge_count"] <= 1

    asyncio.run(exercise())


def test_deferred_paper_hits_do_not_embed_candidates_at_query_time(tmp_path, monkeypatch):
    workdir = str(tmp_path)
    paper = build_evidence_record(evidence_id="pending", content="Transit report", defer_embedding=True)
    local = build_evidence_record(evidence_id="local", content="Transit station")
    EvidenceStore.upsert_many([paper, local], workdir=workdir, embed=False)
    monkeypatch.setattr(EmbeddingProvider, "is_enabled", lambda *_: True)
    monkeypatch.setattr(EmbeddingProvider, "embed", lambda *_: pytest.fail("no compatible model vectors"))
    monkeypatch.setattr(EmbeddingProvider, "embed_many", lambda *_: pytest.fail("no indexing on read"))
    for scope in [["pending"], ["pending", "local"]]:
        hits = EvidenceStore.search(query="Transit", workdir=workdir, allowed_ids=scope)
        assert {h.evidence_id for h in hits} == set(scope)


def test_partial_embedding_index_uses_only_compatible_persisted_vectors(monkeypatch):
    from tcode_agent.memory import retriever
    rows = [("First", [], ""), ("Other", [0.0, 1.0], "v1"), ("Best", [0.0, 1.0], "v2")]
    monkeypatch.setattr(retriever, "build_embedding_with_version", lambda *a, **kw: ([0.0, 1.0], "v2"))
    monkeypatch.setattr(retriever, "build_embeddings_with_version", lambda *a, **kw: pytest.fail("re-embedded"))
    ranked = retriever.semantic_rank(
        query="First", items=rows, text_getter=lambda item: item[0],
        embedding_getter=lambda item: item[1], embedding_version_getter=lambda item: item[2])
    assert [item[0] for item in ranked] == ["Best", "First", "Other"]


def test_scoped_search_keeps_its_filters_when_fusing_vector_hits(tmp_path, monkeypatch):
    workdir = str(tmp_path)
    records = [build_evidence_record(evidence_id=f"ev-{name}", title=f"Transit {name}",
                                     content="rail fixture", defer_embedding=True)
               for name in ("allowed", "hidden", "inactive")]
    EvidenceStore.save(records, workdir=workdir)
    EvidenceStore.set_status("ev-inactive", "retracted", workdir=workdir)
    scope = ["ev-allowed", "ev-inactive"]

    def find(query, **options):
        return [row.evidence_id for row in EvidenceStore.search(query=query, workdir=workdir, **options)]

    assert find("transit", allowed_ids=scope) == ["ev-allowed"]
    assert set(find("transit", allowed_ids=scope, include_inactive=True)) == set(scope)
    assert find("transit", allowed_ids=[]) == []
    with EvidenceStore._open(workdir) as conn:
        maintenance.put_meta(conn, "vector_path", str(tmp_path / "vectors"))
        maintenance.put_meta(conn, "vector_version", "fixture-version")
    monkeypatch.setenv("TCODE_EVIDENCE_SEMANTIC_SEARCH", "1")
    monkeypatch.setattr(EmbeddingProvider, "is_enabled", lambda workdir: True)
    monkeypatch.setattr(EmbeddingProvider, "version", lambda workdir: "fixture-version")
    monkeypatch.setattr(FaissVectorStore, "available", lambda: True)
    monkeypatch.setattr(FaissVectorStore, "exists", lambda path: True)
    monkeypatch.setattr(store, "build_embedding_with_version", lambda *args, **kwargs: ([1.0], "fixture-version"))

    def vector_hits(**kwargs):
        assert kwargs["allowed_ids"] <= set(scope)
        return [("ev-hidden", 0.99), *( (identifier, 0.9) for identifier in sorted(kwargs["allowed_ids"]))]

    monkeypatch.setattr(FaissVectorStore, "search", vector_hits)
    assert find("transit", allowed_ids=scope) == ["ev-allowed"]
    assert set(find("transit", allowed_ids=scope, include_inactive=True)) == set(scope)


def test_index_status_uses_one_metadata_snapshot(tmp_path, monkeypatch):
    workdir = str(tmp_path)
    with EvidenceStore._open(workdir) as conn:
        for key, value in {"vector_path": "fixture", "vector_version": "same", "vector_revision": "4", "revision": "4"}.items():
            maintenance.put_meta(conn, key, value)
    monkeypatch.setenv("TCODE_EVIDENCE_SEMANTIC_SEARCH", "1")
    monkeypatch.setattr(EmbeddingProvider, "is_enabled", lambda workdir: True)
    monkeypatch.setattr(EmbeddingProvider, "version", lambda workdir: "same")
    monkeypatch.setattr(FaissVectorStore, "available", lambda: True)
    statements = []
    connect = store.sqlite_connect

    def trace(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(store, "sqlite_connect", trace)
    ready = maintenance.public_status(workdir)
    assert ready["semantic"] == "ready" and ready["lexical_ready"]
    snapshots = [statement for statement in statements if statement.startswith("SELECT key,value FROM evidence_meta WHERE key IN")]
    assert len(snapshots) == 1 and all(key in snapshots[0] for key in ("maintenance", "revision", "vector_revision"))
    with EvidenceStore._open(workdir) as conn:
        maintenance.put_meta(conn, "revision", "5")
    assert maintenance.public_status(workdir)["semantic"] == "updating"
    with EvidenceStore._open(workdir) as conn:
        maintenance.put_meta(conn, "semantic_query_error_until", time.time() + 60)
    assert maintenance.public_status(workdir)["semantic"] == "degraded"
