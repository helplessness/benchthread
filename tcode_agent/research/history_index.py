"""One resumable background page per account, with short leases and opaque locators."""

from __future__ import annotations

import json
import sqlite3
import time

from . import history_access as access
from .autonomy import Blocked
from .decision_schema import SCOPE_COLUMNS, SCOPE_WHERE
from .decision_store import digest, uid
from .history_sources import DOMAIN, KINDS, PAGE, Reader, watermark
from .models import canonical_json
from .schema import schema_version

LEASE = 90
RETRY = 1200
SOFT_SECONDS = 2
YIELD = 10
GROUPS = 20
# Change only the local projection. Preserve user decisions, check identities and receipts.
MATCH_VERSION = 9


def match_version():
    # Force a clean, local projection when a deployment layer is rolled back
    # or restored. The request identities, watermarks and receipts survive.
    from .followups import enabled
    if not enabled(14):
        return -MATCH_VERSION if enabled() else 0
    return MATCH_VERSION


PROGRESS = "research_history_progress"
SOURCES = "research_history_sources"
CHECKS = "research_history_checks"
_EXCLUSIONS = {"chat": "not_visible", "knowledge": "not_verified", "project": "not_eligible"}


def progress(db, s):
    row = s.one(db, PROGRESS, "1", required=False) if schema_version(db) >= 30 else None
    if row:
        return dict(row, cursor=json.loads(row["cursor"]), stats=json.loads(row["stats"]))


def next_due(db, s, h, now, *, model_at=0):
    row = progress(db, s)
    if not row or row["generation"] != h["generation"]:
        return now
    if s.one(
        db,
        "research_continuation_ops",
        "kind='change' AND state='rebuild' AND round_key LIKE 'history:%'",
        required=False,
        columns="operation_id",
    ):
        return max(now, row["stats"].get("rebuild_after", 0))
    if row["claim"] and row["lease_until"] > now:
        return min(now + 30, row["lease_until"])
    if row["cursor"].get("matching") != match_version():
        return now
    # A previous queue cannot bypass a failed or unfinished source scan.
    if row["phase"] in ("scan", "incomplete"):
        return row["due"]
    due = row["due"] if row["phase"] != "idle" else None
    from .inquiry import enabled
    review = "" if enabled(model=True) else (
        "AND (json_type(coverage,'$.inquiry') IS NULL OR state NOT IN ('waiting','queued'))"
    )
    waiting = db.execute(
        f"""SELECT min(CASE WHEN state IN ('waiting','queued') AND NOT json_extract(coverage,'$.local')
                    THEN max(?,due) ELSE due END)
            FROM {CHECKS} WHERE {SCOPE_WHERE}
            AND state IN ('waiting','queued','reserved','submitted','selected') {review}""",
        (model_at, *s.scope),
    ).fetchone()[0]
    if waiting is not None:
        due = waiting if due is None else min(due, waiting)
    return due


def _start(h):
    return {
        "generation": h["generation"],
        "revision": 0,
        "claim": "",
        "lease_until": 0,
        "due": 0,
        "phase": "scan",
        "cursor": {
            "matching": match_version(),
            "kinds": [k for key in h["sources"] for k in KINDS[key]],
            "position": {},
            "epoch": uid("scan"),
        },
        "stats": {
            "scanned": 0,
            "scanned_by_source": {},
            "excluded": 0,
            "coverage": {},
            "errors": {},
            "groups": 0,
            "attempts": 0,
        },
    }


def _write(db, s, state, now):
    state["revision"] += 1
    db.execute(
        f"""INSERT OR REPLACE INTO {PROGRESS}({SCOPE_COLUMNS},generation,revision,cursor,stats,
        phase,due,claim,lease_until,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            *s.scope,
            state["generation"],
            state["revision"],
            canonical_json(state["cursor"]),
            canonical_json(state["stats"]),
            state["phase"],
            state["due"],
            state["claim"],
            state["lease_until"],
            now,
        ),
    )


def require_current(db, s, h, root):
    """New counter-evidence may invalidate a comparison without changing any selected ref."""
    state = progress(db, s)
    if (
        not state
        or state["generation"] != h["generation"]
        or state["cursor"].get("matching") != match_version()
        or state["phase"] not in ("idle", "compare")
        or state["cursor"].get("again")
        or state["cursor"].get("marker") != watermark(db, s, h, root)
    ):
        raise Blocked("source_changed")


def _changed(state, current):
    previous = state["cursor"].get("marker")
    if not isinstance(previous, dict):
        return set(current)  # Resume cursors written before per-source watermarks.
    return {k for k, stamp in current.items() if previous.get(k) != stamp}


def reconcile(s, h, root, now):
    """Repair missed hints before deciding that a completed scan is still fresh."""
    with s.transaction() as db:
        state = progress(db, s)
        if not state or state["generation"] != h["generation"] or state["phase"] not in ("idle", "compare"):
            return
        if not access.plan_allows(db, s):
            return
        observed = watermark(db, s, h, root)
        changed = _changed(state, observed)
    if changed:
        invalidate(s, h, now, domains=changed, observed=observed)


def _again(cursor, domains):
    previous = cursor.get("again", [])
    cursor["again"] = sorted(set(KINDS if previous is True else previous).union(domains))


def invalidate(s, h, now, *, domains=None, observed=None):
    """No source read here. A write during a running page survives its lease release."""
    changed = set(h["sources"])
    if domains is not None:
        changed.intersection_update(domains)
    if not changed:
        return
    with s.transaction() as db:
        if not progress(db, s):
            return
    with s.transaction(write=True) as db:
        state = progress(db, s)
        if not state or state["generation"] != h["generation"]:
            return
        if observed is not None:
            # Competing recoveries can read the same old high-water mark. A fresh
            # scan takes its own mark at _begin and compares it on completion.
            # A real event (no observed mark) must still survive an active claim.
            if state["phase"] == "scan" and "marker" not in state["cursor"]:
                return
            changed.intersection_update(_changed(state, observed))
            if not changed:
                return
        _again(state["cursor"], changed)
        if state["phase"] == "scan" or state["claim"]:
            state["due"] = now
        else:
            _restart(state, h, now)
        _write(db, s, state, now)


def _retain(stats, previous, domains):
    """Retain coverage counts only for sources with a verified, complete previous pass."""
    counts = {k: previous["scanned_by_source"].get(k, 0) for k in domains}
    coverage = {k: n for k, n in previous["coverage"].items() if k in domains}
    reasons = {_EXCLUSIONS[k] for k in domains}
    excluded = {k: n for k, n in previous.get("excluded_by_reason", {}).items() if k in reasons}
    stats.update(
        scanned_by_source=counts,
        scanned=sum(counts.values()),
        coverage=coverage,
        excluded_by_reason=excluded,
        excluded=sum(excluded.values()),
    )


def _restart(state, h, now):
    retry = _start(h)
    old, stats = state["cursor"], state["stats"]
    retry["stats"]["attempts"] = stats.get("attempts", 0)
    dirty = old.get("again")
    previous = old.get("marker")
    if (
        old.get("matching") == match_version()
        and isinstance(dirty, list)
        and isinstance(previous, dict)
        and not stats["errors"]
        and "scanned_by_source" in stats
    ):
        keep = {k: previous[k] for k in h["sources"] if k not in dirty and k in previous}
        if keep:
            retry["cursor"]["retained"] = keep
            _retain(retry["stats"], stats, keep)
    state.update(phase="scan", cursor=retry["cursor"], stats=retry["stats"], due=now)


def _begin(state, current):
    cursor = state["cursor"]
    cursor["marker"] = current
    previous = cursor.pop("retained", {})
    if previous:
        # A second source may have changed after the hint but before this
        # worker acquired its page. Never promote the new stamp over old rows.
        keep = {k for k, stamp in previous.items() if current.get(k) == stamp}
        _retain(state["stats"], state["stats"], keep)
        cursor["kinds"] = [k for k in cursor["kinds"] if DOMAIN[k] not in keep]
        cursor["refresh"] = list(cursor["kinds"])


def claim(s, h, now):
    with s.transaction(write=True) as db:
        # An old queued worker must never reset a newer generation's index.
        access.check_work(s, h, now)
        if not access.plan_allows(db, s):
            return
        state = progress(db, s)
        if state and state["generation"] != h["generation"]:
            access.reset(db, s)
            state = None
        if not state:
            state = _start(h)
        elif state["claim"] and state["lease_until"] > now:
            return
        elif state["cursor"].get("matching") != match_version():
            _restart(state, h, now)
        elif state["phase"] == "idle" or state["due"] > now:
            return
        elif state["phase"] == "incomplete":
            _restart(state, h, now)
        state.update(claim=uid("page"), lease_until=now + LEASE)
        _write(db, s, state, now)
        return state


def _report_versions(reader, locs, refresh):
    """Page-local projection cache for plain reports, never input to a decision.

    A batch with attachments, a goal or a linked chat still goes through its own
    reader. Hash every field consumed by Reader._experiment for a plain report.
    The lease serializes the index writes. A grant or matching change starts a
    full pass, and the normal review/submit fences still reopen every original.
    """
    if not locs or "project" not in reader.h["sources"]:
        return {}, set()
    reader._guard()
    ids = {loc["id"]: digest(loc) for loc in locs}
    slots = ",".join("?" * len(ids))
    # An edit to a committed stage can leave its headline intact.
    stage_stamp = ",updated_at" if reader.h.get("inquiry") else ""
    stamps = {
        row[0]: digest(tuple(row))
        for row in reader.db.execute(
            f"""SELECT experiment_id,title,status,workflow_run_id,frozen_at,result_summary{stage_stamp}
                 FROM research_experiments WHERE {SCOPE_WHERE}
                 AND experiment_id IN ({slots}) AND length(result_summary)<=20000""",
            (*reader.s.scope, *ids),
        )
    }
    if not refresh:
        return stamps, set()
    previous = dict(reader.db.execute(
        f"""SELECT source_id,seen FROM {SOURCES} WHERE {SCOPE_WHERE}
            AND kind='experiment' AND status='active' AND source_id IN ({slots})""",
        (*reader.s.scope, *ids.values()),
    ))
    return stamps, {
        ids[key] for key, stamp in stamps.items()
        if previous.get(ids[key], "").partition("|")[2] == stamp
    }


def _scan(reader, state, deadline):
    cursor, stats = state["cursor"], state["stats"]
    rows = {}
    budget = PAGE
    while budget and cursor["kinds"] and time.monotonic() < deadline:
        kind = cursor["kinds"][0]
        try:
            if cursor.get("carry"):
                locs, next_pos, end = cursor.pop("carry")
            else:
                locs, next_pos, end = reader.page(kind, cursor["position"], budget)
        except Blocked:
            raise
        except (ValueError, LookupError, OSError, sqlite3.Error):
            stats["errors"][kind] = "unavailable"
            locs, next_pos, end = [], {}, True
        stamps, unchanged = {}, set()
        if kind == "experiment":
            stamps, unchanged = _report_versions(reader, locs, "refresh" in cursor)
        for pos, loc in enumerate(locs):
            if not budget or (pos and time.monotonic() >= deadline):
                cursor["carry"] = [locs[pos:], next_pos, end]
                return rows
            budget -= 1
            stats["scanned"] += 1
            counts = stats.setdefault("scanned_by_source", {})
            counts[DOMAIN[kind]] = counts.get(DOMAIN[kind], 0) + 1
            if unchanged and (key := digest(loc)) in unchanged:
                rows[key] = {"retained": True}
                continue
            try:
                item = reader.read(loc)
                if not item or not item.text:
                    raise LookupError()
                meta = item.metadata()
                if stamps and loc["id"] in stamps:
                    meta["stamp"] = stamps[loc["id"]]
                from .history_relations import keys
                meta["links"] = keys(item)
            except Blocked:
                raise
            except (LookupError, ValueError, StopIteration):
                stats["excluded"] += 1
                reason = _EXCLUSIONS[DOMAIN[kind]]
                counts = stats.setdefault("excluded_by_reason", {})
                counts[reason] = counts.get(reason, 0) + 1
                continue
            except (OSError, sqlite3.Error):
                stats["errors"][kind] = "unavailable"
                continue
            domain = DOMAIN[kind]
            if item.ident not in rows:
                stats["coverage"][domain] = stats["coverage"].get(domain, 0) + 1
            rows[item.ident] = meta
        cursor["position"] = next_pos
        if end:
            cursor["kinds"].pop(0)
            cursor["position"] = {}
    return rows


def _persist(db, s, state, rows, now):
    from . import followups, history_relations
    epoch = state["cursor"]["epoch"]
    retained = [k for k, v in rows.items() if v.get("retained")]
    if retained:
        keys = ",".join("?" * len(retained))
        cursor = db.execute(
            f"""UPDATE {SOURCES} SET seen=? || substr(seen,instr(seen,'|'))
                WHERE {SCOPE_WHERE} AND status='active' AND source_id IN ({keys})""",
            (epoch, *s.scope, *retained),
        )
        if cursor.rowcount != len(retained):
            raise Blocked("history_changed")
        rows = {k: v for k, v in rows.items() if not v.get("retained")}
    # A changed report with unchanged public text (e.g. a title edit) still
    # replaces its stamp and recomputes all comparison terms.
    if "refresh" in state["cursor"]:
        ordinary = {k: v for k, v in rows.items() if "stamp" not in v}
        if same := history_relations.unchanged(db, s, ordinary):
            keys = ",".join("?" * len(same))
            db.execute(f"UPDATE {SOURCES} SET seen=? WHERE {SCOPE_WHERE} AND source_id IN ({keys})",
                       (epoch, *s.scope, *same))
            rows = {k: v for k, v in rows.items() if k not in same}
    followups.mark_sources(db,s,rows,compared="refresh" in state["cursor"])
    sql = f"""INSERT INTO {SOURCES}({SCOPE_COLUMNS},source_id,kind,locator,fact_root,source_version,
        essence,tags,topic,role,seen,status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,'active')
        ON CONFLICT({SCOPE_COLUMNS},source_id) DO UPDATE SET
        kind=excluded.kind, locator=excluded.locator, fact_root=excluded.fact_root,
        source_version=excluded.source_version, essence=excluded.essence, tags=excluded.tags,
        topic=excluded.topic,role=excluded.role,seen=excluded.seen,status='active'"""
    columns = (
        "source_id",
        "kind",
        "locator",
        "fact_root",
        "source_version",
        "essence",
        "tags",
        "topic",
        "role",
    )
    db.executemany(sql, (
        (*s.scope, *(r[k] for k in columns), epoch + ("|" + r["stamp"] if "stamp" in r else ""))
        for r in rows.values()
    ))
    history_relations.update(db, s, rows)
    if state["cursor"]["kinds"]:
        state["due"] = now + YIELD
        return
    if state["stats"]["errors"]:
        state.update(phase="incomplete", due=now + RETRY)
        return
    # A partial pass can retire missing locators only in its own sources.
    kinds = state["cursor"].pop("refresh", list(DOMAIN))
    slots = ",".join("?" for _ in kinds)
    retired = db.execute(
        f"UPDATE {SOURCES} SET status='missing',locator='{{}}',tags='[]',seen='' WHERE {SCOPE_WHERE} "
        f"AND substr(seen,1,?)<>? AND status='active' AND kind IN ({slots}) RETURNING source_id",
        (*s.scope, len(epoch), epoch, *kinds),
    ).fetchall()
    from .history_findings import retract_invalid

    retract_invalid(db, s)
    missing = [r[0] for r in retired]
    history_relations.retire(db, s, missing)
    followups.mark_sources(db,s,{},removed=missing)
    # Rebuild the open queue from this complete pass. A previous direction
    # may now be settled or no longer useful, even if its own refs are intact.
    # Never reset a request receipt or consume another attempt.
    db.execute(
        f"UPDATE {CHECKS} SET state='stale',reason='source_changed',updated=? WHERE {SCOPE_WHERE} "
        "AND state IN ('queued','waiting') AND request_id='' AND json_type(coverage,'$.inquiry') IS NULL",
        (now, *s.scope),
    )
    stats = state["stats"]
    # _begin retained only domains with an identical source watermark. Recount
    # exactly the kinds refreshed, including those that now have zero records.
    # This keeps a single project edit off the entire chat index.
    refreshed = {DOMAIN[kind] for kind in kinds}
    stats["coverage"] = {d: n for d, n in stats["coverage"].items() if d not in refreshed}
    for kind, count in db.execute(
        f"SELECT kind,count(*) FROM {SOURCES} WHERE {SCOPE_WHERE} "
        f"AND kind IN ({slots}) AND status='active' GROUP BY kind", (*s.scope, *kinds)
    ):
        key = DOMAIN[kind]
        stats["coverage"][key] = stats["coverage"].get(key, 0) + count
    stats["completed"] = now
    state.update(phase="compare", due=now)


def advance(control, s, h, now):
    """Persist cursor and records together. Selection is outside the write lock."""
    deadline = time.monotonic() + SOFT_SECONDS
    state = claim(s, h, now)
    if not state:
        return False
    rows, groups, results, end = {}, 0, [], False
    token = state["claim"]
    try:
        if state["phase"] == "scan":
            with s.transaction() as db, Reader(db, s, h, control.root, now, background=True) as reader:
                if "marker" not in state["cursor"]:
                    _begin(state, watermark(db, s, h, control.root))
                rows = _scan(reader, state, deadline)
                if not state["cursor"]["kinds"] and not state["stats"]["errors"]:
                    changed = _changed(state, watermark(db, s, h, control.root))
                    if changed:
                        _again(state["cursor"], changed)
            access.check_work(s, h, now)
            with s.transaction(write=True) as db:
                _assert_claim(db, s, state)
                _persist(db, s, state, rows, now)
                if state["cursor"].get("again") and not state["cursor"]["kinds"]:
                    _restart(state, h, now + YIELD)
                    state.update(claim="", lease_until=0)
                    _write(db, s, state, now)
                    return True
                _write(db, s, state, now)
        if state["phase"] == "compare" and time.monotonic() < deadline:
            from .history_review import compare

            with s.transaction() as db, Reader(db, s, h, control.root, now, background=True) as reader:
                results, groups, end = compare(reader, state["cursor"], deadline, GROUPS)
        access.check_work(s, h, now)
        with s.transaction(write=True) as db:
            _assert_claim(db, s, state)
            if state["cursor"].get("again") and not state["cursor"].get("kinds"):
                _restart(state, h, now + YIELD)
            if state["phase"] == "compare":
                from .history_review import enqueue

                for check in results:
                    enqueue(db, s, check, now, h)
                state["stats"]["groups"] += groups
                state.update(phase="idle" if end else "compare", due=0 if end else now + YIELD)
            state.update(claim="", lease_until=0)
            if state["cursor"].get("again") and state["phase"] != "scan":
                _restart(state, h, now + YIELD)
            _write(db, s, state, now)
        return True
    except BaseException:
        with s.transaction(write=True) as db:
            latest = progress(db, s)
            if latest and latest["claim"] == token:
                latest.update(claim="", lease_until=0, due=now + RETRY)
                _write(db, s, latest, now)
        raise


def _assert_claim(db, s, state):
    latest = progress(db, s)
    if not latest or latest["claim"] != state["claim"] or not access.plan_allows(db, s):
        raise Blocked("history_changed")
    if pending := latest["cursor"].get("again"):
        _again(state["cursor"], KINDS if pending is True else pending)
