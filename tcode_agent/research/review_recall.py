"""Find conditional retry notes in authorized projects. They are never evidence or dispatch instructions."""

from __future__ import annotations

from contextlib import closing
import json

from .config import load_research_settings
from .decision_materials import materials
from .decision_store import DecisionStore, digest
from .protocols import ISSUES, stale_observation
from .schema import schema_version
from .store import ResearchEventStore


def _allowed(owner):
    config = load_research_settings()
    return config.knowledge_links_active and config.mode_for(owner["tenant_id"], owner["user_id"]) == "suggest"


def matches(owner, projects, queries, limit):
    if not projects or not queries or not _allowed(owner):
        return []
    db = ResearchEventStore.read_connection(owner["workdir"])
    if db is None:
        return []
    with closing(db):
        if schema_version(db) < 29:
            return []
        conditions = " OR ".join("instr(lower(context),lower(?))>0" for _ in queries)
        selected = ",".join("?" for _ in projects)
        kinds = ",".join("?" for _ in ISSUES)
        return db.execute(
            f"""WITH candidates AS (
                SELECT research_id,note_id,sequence,
                       json_extract(body,'$.title')||' '||json_extract(body,'$.condition')||' '||
                       json_extract(body,'$.retry') AS context
                  FROM research_review_notes
                 WHERE tenant_id=? AND user_id=? AND workspace_id=?
                   AND research_id IN ({selected}) AND kind IN ({kinds}))
                SELECT research_id,note_id FROM candidates WHERE {conditions}
                 ORDER BY sequence DESC LIMIT ?""",
            (
                owner["tenant_id"],
                owner["user_id"],
                owner["workspace_id"],
                *projects,
                *ISSUES,
                *queries,
                max(1, min(limit * 2, 40)),
            ),
        ).fetchall()


def citation(owner, project, key):
    """Resolve again at read time, even for an earlier search or pinned link."""
    unavailable = "旧复核记录已失效或无权访问"
    if not _allowed(owner):
        raise LookupError(unavailable)
    s = DecisionStore(research_id=project, **owner)
    with s.transaction(review=True) as db:
        s.one(db, "research_projects", "status IN ('active','archived')", columns="research_id")
        row = s.one(db, "research_review_notes", "note_id=?", key)
        if row["kind"] not in ISSUES:
            raise LookupError(unavailable)
        subject = row["subject"]
        body = json.loads(row["body"])
        dataset = s.one(db, "research_observations", "dataset_id=?", subject, required=False)
        if dataset:
            if s.one(
                db, "research_observations", "json_extract(body,'$.supersedes_id')=?", subject, required=False
            ) or stale_observation(s, dataset["protocol_id"], json.loads(dataset["body"]), materials(db, s)):
                raise LookupError(unavailable)
            revision = dataset["digest"]
        else:
            exp = s.one(db, "research_experiments", "experiment_id=?", subject)
            revision = digest([exp["hypothesis_id"], exp["hypothesis_revision"]])
            if revision != body["scope"]:
                raise LookupError(unavailable)
        return dict(
            title=body["title"],
            status="historical",
            kind="重试条件",
            content=body["condition"] + " · " + body["title"] + "。重试条件为" + body["retry"] + "。",
            source_revision=digest([row["note_id"], revision]),
            evidence_ids=[],
            source_notice="其他条件下仍可复查，仅作历史提示，不自动排除路线。",
        )
