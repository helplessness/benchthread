"""Owner-scoped observations of a suggestion. Never an approval or a quality score."""

from __future__ import annotations

import json
import time

from pydantic import Field

from . import followups
from .decision_models import Contract, Count
from .decision_schema import SCOPE_WHERE
from .decision_store import Conflict, digest, insert, require_version, uid
from .models import canonical_json, utc_now_iso
from .schema import schema_version

TABLE = "research_review_notes"
VERSION = "discovery-observation/1"


class Exposure(Contract):
    revision: Count
    version: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")


def _enabled(db):
    return followups.enabled(16) and schema_version(db) >= 32


def _anchor(s, key, body):
    return digest(
        [
            VERSION,
            s.scope,
            key,
            body["origin_revision"],
            body["generation"],
            body["check"],
        ]
    )


def _token(s, key, body, revision):
    return digest([_anchor(s, key, body), revision, body["watermark"]])


def observe(db, s, key, body, revision, stage):
    if not _enabled(db):
        return
    anchor = _anchor(s, key, body)
    subject = digest([anchor, revision, stage])
    if s.one(db, TABLE, "kind='finding_use' AND subject=?", subject, required=False):
        return
    observation = {
        "history": True,
        "generation": body["generation"],
        "version": VERSION,
        "anchor": anchor,
        "revision": revision,
        "stage": stage,
        "method": body["via"],
        "check": body["check"],
        "actor": "client"
        if stage == "displayed"
        else "system"
        if stage == "selected"
        else "owner",
        "efficacy_verified": False,
    }
    if stage == "selected":
        observation.update(
            references=digest(body["refs"]), source_count=len(body["refs"])
        )
    insert(
        db,
        TABLE,
        s.scope,
        kind="finding_use",
        subject=subject,
        note_id=uid("review"),
        body=canonical_json(observation),
        created_at=utc_now_iso(),
    )


def exposed(s, key, cmd):
    from . import history_findings as findings

    h = findings._access(s)
    with s.transaction(write=True) as db:
        if not _enabled(db):
            raise LookupError()
        row, body = findings._load(db, s, key, h)
        require_version(row["revision"], cmd.revision)
        if cmd.version != _token(s, key, body, cmd.revision):
            raise Conflict("这条建议已经更新")
        findings._resolve(db, s, row, body, h, time.time())
        observe(db, s, key, body, cmd.revision, "displayed")
        findings.access.current(s, expected=h["generation"])
        return {"recorded": True}


def project(db, s, row, body, h):
    """Leave absent stages unknown. A visible heading alone implies no reading or adoption."""
    if not _enabled(db):
        return
    key = row["finding_id"]
    anchor = _anchor(s, key, body)
    events = [
        json.loads(r[0])
        for r in db.execute(
            f"""SELECT body FROM {TABLE} WHERE {SCOPE_WHERE}
        AND kind='finding_use' AND json_extract(body,'$.anchor')=? ORDER BY sequence""",
            (*s.scope, anchor),
        )
    ]
    trace = {
        k: None
        for k in (
            "found",
            "selected",
            "displayed",
            "ignored",
            "adopted",
            "approved",
            "accepted",
            "completed",
            "evidence",
        )
    }
    check = s.one(
        db, "research_history_checks", "check_id=?", body["check"], required=False
    )
    if check and json.loads(check["refs"]) == body["refs"]:
        trace["found"] = True
    feedback = []
    for event in events:
        stage = event["stage"]
        if stage == "selected" and event["references"] == digest(body["refs"]):
            trace["selected"] = True
        elif stage == "displayed":
            trace["displayed"] = True
        elif stage in ("restore", "snooze", "ignore", "incorrect", "known"):
            feedback.append({"stage": stage, "revision": event["revision"]})
            if stage == "ignore":
                trace["ignored"] = True
        elif stage in ("track", "follow"):
            # Explicit adoption of this suggestion for tracking, not a method validation.
            trace["adopted"] = True
    qid = body.get("tracked")
    follow = followups.get(db, s, qid) if qid else None
    if (
        follow
        and follow["finding_id"] == key
        and follow["generation"] == body["generation"]
    ):
        from . import question_results

        for link in db.execute(
            f"""SELECT * FROM research_job_links WHERE {SCOPE_WHERE}
                AND question_id=? ORDER BY created""",
            (*s.scope, qid),
        ):
            info = json.loads(link["receipt"])
            if info.get("approval"):
                trace["approved"] = True
            if link["accepted_id"] and info.get("accepted_at"):
                trace["accepted"] = True
            if (
                info.get("started_at")
                and info.get("returned_at")
                and info.get("outcome") in ("validated", "stale", "invalid")
            ):
                trace["completed"] = True
        if follow["state"] == "active":
            try:
                followups._verify(db, s, follow, h, time.time())
                if question_results.verified(db, s, follow) or json.loads(
                    follow["result"]
                ).get("observed"):
                    trace["evidence"] = True
            except followups.UNAVAILABLE:
                pass
    return {
        "stages": trace,
        "feedback": feedback,
        "efficacy_verified": False,
        "adoption_scope": "tracking",
        "exposure": None
        if any(
            e["stage"] == "displayed" and e["revision"] == row["revision"]
            for e in events
        )
        else _token(s, key, body, row["revision"]),
    }
