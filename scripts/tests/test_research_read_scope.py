from contextlib import closing

from tcode_agent.evidence import EvidenceStore, build_evidence_record
from tcode_agent.memory.embedding_provider import EmbeddingProvider
from tcode_agent.research.read_service import ResearchReadService
from tcode_agent.research.store import ResearchEventStore
from tcode_agent.research.topic_store import ResearchTopicStore


OWNER = {"tenant_id": "tenant", "user_id": "user", "workspace_id": "workspace"}


def test_exact_project_lookup_can_read_old_archived_projects(tmp_path):
    workdir = str(tmp_path)
    ResearchEventStore.ensure_initialized(workdir)
    with closing(ResearchEventStore._connect(workdir)) as conn, conn:
        conn.execute("BEGIN")
        conn.executemany(
            """INSERT INTO research_projects(research_id,schema_version,tenant_id,user_id,workspace_id,
               title,status,created_at,updated_at,idempotency_key)
               VALUES (?,1,?,?,?,?,'archived','',?,?)""",
            [(f"project-{i}", *OWNER.values(), f"Archived {i}", f"{i:05}", str(i)) for i in range(1002)],
        )
    project = ResearchTopicStore.get_project("project-0", **OWNER, workdir=workdir)
    assert project and project.title == "Archived 0" and project.status == "archived"
    foreign = {**OWNER, "workspace_id": "other"}
    assert ResearchTopicStore.get_project("project-0", **foreign, workdir=workdir) is None


def test_search_reads_only_linked_scopes_and_preserves_counts(tmp_path, monkeypatch):
    workdir = str(tmp_path)
    monkeypatch.setenv("TCODE_EVIDENCE_BACKGROUND_INDEX", "0")
    monkeypatch.setenv("TCODE_EVIDENCE_SEMANTIC_SEARCH", "0")
    monkeypatch.setattr(EmbeddingProvider, "is_enabled", lambda workdir: False)
    project, _ = ResearchTopicStore.ensure_project(**OWNER, title="Research fixture", workdir=workdir)
    research_id = project.research_id
    linked = [
        ("evidence", "ev-linked", "active", "", OWNER),
        ("evidence", "ev-linked", "active", "", OWNER),
        ("evidence", "event:internal", "active", "", OWNER),
        ("evidence", "ev-removed", "removed", "", OWNER),
        ("evidence", "ev-outside", "active", "replacement", OWNER),
        ("evidence", "ev-outside", "active", "", {**OWNER, "user_id": "other"}),
        ("paper", "paper-a", "active", "", OWNER),
        *(("wiki_page", f"page-{i:04}", "active", "", OWNER) for i in range(801)),
    ]
    with closing(ResearchEventStore._connect(workdir)) as conn, conn:
        conn.execute("BEGIN")
        conn.executemany(
            """INSERT INTO research_knowledge_links(link_id,link_key,idempotency_key,schema_version,
               tenant_id,user_id,workspace_id,research_id,subject_type,subject_id,object_type,
               object_id,relation,state,superseded_by,created_at,updated_at)
               VALUES (?,?,?,1,?,?,?,?,'finding',?,?,?,'supports',?,?,'','')""",
            [(str(i), str(i), str(i), *owner.values(), research_id, f"finding-{i}", kind, key, state, superseded)
             for i, (kind, key, state, superseded, owner) in enumerate(linked)],
        )
    EvidenceStore.save([build_evidence_record(evidence_id=key, title="Transit fixture", content="rail", workdir=workdir)
                        for key in ("ev-linked", "ev-outside")], workdir=workdir)
    reader = ResearchReadService(**OWNER, workdir=workdir)

    connections = []
    connect = reader._connect

    def traced():
        db = connect()
        connections.append(db)
        return db

    monkeypatch.setattr(reader, "_connect", traced)
    scopes = reader._linked_search_scopes(research_id)
    assert len(connections) == 1
    assert scopes["evidence"]["ids"] == ["ev-linked"]
    assert scopes["paper"]["ids"] == ["paper-a"]
    assert scopes["wiki_page"]["total_count"] == 801
    assert scopes["wiki_page"]["ids"] == [f"page-{i:04}" for i in range(800)]
    result = reader.search(research_id, "transit")
    assert [item["evidence_id"] for item in result["evidence"]] == ["ev-linked"]
    assert result["scope"]["wiki_page"]["loaded_count"] == 800 and not result["scope"]["complete"]
