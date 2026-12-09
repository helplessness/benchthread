from contextlib import closing

import pytest

from tcode_agent.research.experience_models import ResearchExperienceItem
from tcode_agent.research.experience_store import ResearchExperienceStore
from tcode_agent.research.models import sha256_text
from tcode_agent.research.read_service import ResearchReadService, _cursor_encode
from tcode_agent.research.store import ResearchEventStore
from tcode_agent.research.topic_store import ResearchTopicStore


OWNER = {"tenant_id": "tenant", "user_id": "user", "workspace_id": "workspace"}


def _project(tmp_path):
    workdir = str(tmp_path)
    project, _ = ResearchTopicStore.ensure_project(**OWNER, title="Transit fixture", workdir=workdir)
    return project.research_id, ResearchReadService(**OWNER, workdir=workdir)


def _append(workdir, research_id, *, key, title, durability="durable", occurred_at="2026-01-01T00:00:00Z"):
    item, _ = ResearchExperienceStore.append(
        **OWNER, workdir=workdir, experience_key=key, kind="method", title=title, summary=title,
        durability=durability, occurred_at=occurred_at, source_research_ids=[research_id] if research_id else [],
        artifact_refs=[{"name": key}],
    )
    return item


def test_research_experience_page_decodes_only_results_and_accepts_existing_cursors(tmp_path, monkeypatch):
    research_id, reader = _project(tmp_path)
    workdir = str(tmp_path)
    strongest = _append(workdir, research_id, key="two", title="rail transfer")
    second = _append(workdir, research_id, key="two-support", title="rail transfer", durability="supporting")
    third = _append(workdir, research_id, key="one", title="rail", occurred_at="2026-02-01T00:00:00Z")
    _append(workdir, research_id, key="skip", title="ferry")
    unrelated = _append(workdir, "", key="foreign-scope", title="rail transfer")
    with closing(ResearchEventStore._connect(workdir)) as db:
        db.execute(
            "INSERT INTO research_object_scopes(scope_link_id,schema_version,tenant_id,user_id,workspace_id,"
            "object_type,object_id,research_id,created_at,idempotency_key) "
            "VALUES ('wrong-owner',1,'tenant','other-user','workspace','experience',?,?,'','wrong-owner')",
            (unrelated.experience_id, research_id),
        )

    decoded = []
    original_decode = ResearchExperienceItem.from_row

    def observe(row):
        decoded.append(row["experience_id"])
        return original_decode(row)

    monkeypatch.setattr(ResearchExperienceItem, "from_row", observe)
    query = "rail transfer"
    page = reader.list_experience(research_id, query=query, limit=2)
    assert [row["experience_id"] for row in page["items"]] == [strongest.experience_id, second.experience_id]
    assert set(decoded) == {strongest.experience_id, second.experience_id} and len(decoded) == 2
    assert page["items"][0]["retrieval"] == {"matched_terms": ["transfer", "rail"], "score": 5.0}
    assert page["items"][0]["artifact_refs"] == [{"name": "two"}]
    old_cursor = _cursor_encode("experience", {"query_hash": sha256_text(query), "storage": "persistent", "offset": 2})
    assert page["next_cursor"] == old_cursor
    rest = reader.list_experience(research_id, query=query, limit=2, cursor=old_cursor)
    assert [item["experience_id"] for item in rest["items"]] == [third.experience_id]
    assert rest["page_complete"] and not rest["next_cursor"] and not rest["complete"]
    assert decoded[-1] == third.experience_id and len(decoded) == 3
    with pytest.raises(ValueError, match="cursor does not match query"):
        reader.list_experience(research_id, query="different", cursor=old_cursor)
    end_cursor = _cursor_encode("experience", {"query_hash": sha256_text(query), "storage": "persistent", "offset": 5000})
    end = reader.list_experience(research_id, query=query, cursor=end_cursor)
    assert end["storage"] == "persistent" and end["page_complete"] and end["items"] == []
    assert len(decoded) == 3
    missing = reader.list_experience(research_id, query="airplane")
    assert missing["storage"] == "persistent" and missing["complete"] and missing["items"] == []


def test_experience_scoring_and_payload_share_a_sqlite_snapshot(tmp_path):
    research_id, reader = _project(tmp_path)
    workdir = str(tmp_path)
    old = _append(workdir, research_id, key="revision", title="old rail")

    def score(title, summary, kind, durability):
        _append(workdir, research_id, key="revision", title="new rail")
        return 1.0

    page = ResearchExperienceStore.rank_project_page(
        **OWNER, research_id=research_id, workdir=workdir, settings=reader.settings,
        score=score, offset=0, limit=1,
    )
    assert page == ([(old, 1.0)], False)
    newest = reader.list_experience(research_id, query="rail")
    assert newest["items"][0]["title"] == "new rail" and newest["items"][0]["revision"] == 2


def test_experience_without_persistent_records_uses_episode_cursor(tmp_path, monkeypatch):
    research_id, reader = _project(tmp_path)
    calls = []

    def list_episodes(project, *, query, limit, cursor):
        calls.append(cursor)
        text = "second rail decision" if cursor else "first rail decision"
        return {"items": [{"episode_id": text, "decisions": [{"value": text}], "started_at": "time"}],
                "next_cursor": "episodes-2" if not cursor else ""}

    monkeypatch.setattr(reader, "list_episodes", list_episodes)
    first = reader.list_experience(research_id, query="rail")
    second = reader.list_experience(research_id, query="rail", cursor=first["next_cursor"])
    assert calls == ["", "episodes-2"]
    assert [page["items"][0]["content"] for page in (first, second)] == ["first rail decision", "second rail decision"]
    assert "storage" not in first and second["page_complete"]
