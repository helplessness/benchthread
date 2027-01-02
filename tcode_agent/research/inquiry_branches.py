"""Freeze and claim the read-only children of a single inquiry step.

Children never touch the parent's projection. Only the claimant of the frozen
set may reduce its outputs, in stable order, after checking the original again.
"""

from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass

from . import followups
from .decision_schema import SCOPE_WHERE
from .decision_store import Conflict, digest, insert, uid
from .models import canonical_json

BATCHES = "research_paper_batches"
TABLE = "research_inquiry_branches"
LEASE = 180
MAX_ACTIVE = 2
FINAL = ("done", "failed", "timeout", "stopped", "unconfirmed")


@dataclass(frozen=True)
class Direction:
    key: str
    source: str
    after: tuple[str, ...] = ()
    required: bool = True


def layers(choices):
    """At most three directions. Never launch a child whose prerequisites are missing."""
    pending = {d.key: d for d in choices}
    if (
        not 1 <= len(pending) <= 3
        or len(pending) != len(choices)
        or any(
            not d.key
            or not d.source
            or len(set(d.after)) != len(d.after)
            or not set(d.after) <= pending.keys()
            for d in choices
        )
    ):
        raise ValueError("调查方向或依赖重复、缺失")
    result = []
    while pending:
        ready = sorted(
            (d for d in pending.values() if not (pending.keys() & set(d.after))),
            key=lambda d: (not d.required, d.key),
        )
        if not ready:
            raise ValueError("调查方向互相依赖")
        result.append(ready)
        for d in ready:
            del pending[d.key]
    return result


def define(db, s, batch, choices, now):
    layers(choices)
    for d in choices:
        insert(
            db,
            TABLE,
            s.scope,
            run_id=batch["run_id"],
            position=batch["position"],
            batch_id=batch["batch_id"],
            branch=d.key,
            snapshot=batch["snapshot"],
            binding=batch["binding"],
            dependencies=canonical_json(asdict(d)),
            required=int(d.required),
            deadline=min(batch["expires"], now + LEASE),
            operation=digest([s.scope, batch["operation"], asdict(d)]),
            state="queued",
            updated=now,
        )


def members(db, s, batch):
    return [
        dict(r)
        for r in db.execute(
            f"SELECT * FROM {TABLE} WHERE {SCOPE_WHERE} AND batch_id=? ORDER BY branch",
            (*s.scope, batch["batch_id"]),
        )
    ]


def validate(db, s, batch, now, *, branch=None):
    current = s.one(db, BATCHES, "batch_id=?", batch["batch_id"])
    if (
        current["state"] != "active"
        or current["claim"] != batch["claim"]
        or current["lease_until"] <= now
        or current["expires"] <= now
        or any(
            current[k] != batch[k]
            for k in (
                "snapshot",
                "binding",
                "generation",
                "operation",
                "plan",
                "revision",
            )
        )
    ):
        raise Conflict("当前调查已变化")
    if branch:
        item = s.one(
            db, TABLE, "batch_id=? AND branch=?", batch["batch_id"], branch["branch"]
        )
        if (
            item["claim"] != branch["claim"]
            or item["state"] != "active"
            or item["deadline"] <= now
            or item["lease_until"] <= now
            or item["binding"] != batch["binding"]
            or item["operation"] != branch["operation"]
            or item["snapshot"] != batch["snapshot"]
        ):
            raise Conflict("本次读取已结束")
    return current


def claim(db, s, batch, now):
    token = uid("investigate")
    until = min(now + LEASE + 5, batch["expires"])
    if not db.execute(
        f"UPDATE {BATCHES} SET state='active',claim=?,lease_until=?,updated=? WHERE {SCOPE_WHERE} "
        "AND batch_id=? AND revision=? AND state IN ('queued','active') AND lease_until<=? AND due<=? AND expires>?",
        (
            token,
            until,
            now,
            *s.scope,
            batch["batch_id"],
            batch["revision"],
            now,
            now,
            now,
        ),
    ).rowcount:
        return
    # A persisted send marker means the original receipt alone can resolve the operation.
    db.execute(
        f"""UPDATE {TABLE} SET state=CASE WHEN request_id<>'' THEN 'unconfirmed' ELSE 'queued' END,
            claim='',lease_until=0,updated=? WHERE {SCOPE_WHERE} AND batch_id=? AND state='active' AND lease_until<=?""",
        (now, *s.scope, batch["batch_id"], now),
    )
    db.execute(
        f"""UPDATE {TABLE} SET deadline=? WHERE {SCOPE_WHERE} AND batch_id=? AND state='queued'""",
        (min(now + LEASE, batch["expires"]), *s.scope, batch["batch_id"]),
    )
    return dict(batch, claim=token, lease_until=until, state="active", updated=now)


def _take(db, s, batch, row, now):
    validate(db, s, batch, now)
    token = uid("reader")
    if not db.execute(
        f"""UPDATE {TABLE} SET claim=?,lease_until=?,state='active',updated=? WHERE {SCOPE_WHERE}
            AND batch_id=? AND branch=? AND operation=? AND state='queued' AND deadline>? AND binding=?""",
        (
            token,
            batch["lease_until"],
            now,
            *s.scope,
            batch["batch_id"],
            row["branch"],
            row["operation"],
            now,
            batch["binding"],
        ),
    ).rowcount:
        raise Conflict("已有读取者")
    return dict(row, claim=token, state="active", lease_until=batch["lease_until"])


def _finish(db, s, batch, row, now, state, data):
    validate(db, s, batch, now, branch=row)
    db.execute(
        f"""UPDATE {TABLE} SET state=?,result=?,updated=?,claim='',lease_until=0 WHERE {SCOPE_WHERE}
            AND batch_id=? AND branch=? AND claim=?""",
        (
            state,
            canonical_json(data),
            now,
            *s.scope,
            batch["batch_id"],
            row["branch"],
            row["claim"],
        ),
    )


def run(
    s, batch, clock, *, guard, fetch, evaluate, merge, serial=False, timeout=LEASE - 2
):
    """Each call opens its own scoped connections. A shared source is fetched once."""
    with s.transaction() as db:
        validate(db, s, batch, clock())
        rows = members(db, s, batch)
    spec = [Direction(**json.loads(row["dependencies"])) for row in rows]
    if (
        any(
            d.key != row["branch"]
            or d.required != bool(row["required"])
            or row["operation"] != digest([s.scope, batch["operation"], asdict(d)])
            for row, d in zip(rows, spec, strict=True)
        )
        or [asdict(d) for d in spec] != json.loads(batch["plan"])["directions"]
    ):
        raise Conflict("调查方向已变化")
    order = layers(spec)
    started = time.monotonic()
    limit = 1 if serial or not followups.enabled(22) else MAX_ACTIVE
    stop = False
    cache = {}
    pool = ThreadPoolExecutor(max_workers=limit, thread_name_prefix="inquiry-read")

    def read(group):
        source = group[0][0].source
        try:
            if source not in cache:
                cache[source] = fetch(source, group[0][1], clock)
        except Exception:  # noqa: BLE001 - isolate independent readers, never publish their exceptions
            cache[source] = None
        for d, row in group:
            try:
                result = (
                    evaluate(d, cache[source]) if cache[source] is not None else None
                )
            except (TypeError, ValueError, LookupError):
                result = None
            with s.transaction(write=True) as db:
                guard(db, batch, clock())
                _finish(
                    db,
                    s,
                    batch,
                    row,
                    clock(),
                    "done" if result is not None else "failed",
                    result or {},
                )

    try:
        for layer in order:
            with s.transaction() as db:
                saved = {r["branch"]: r for r in members(db, s, batch)}
            groups = {}
            for d in layer:
                row = saved[d.key]
                if row["state"] != "queued" or any(
                    saved[k]["state"] != "done" for k in d.after
                ):
                    continue
                groups.setdefault(d.source, []).append((d, row))
            pending = list(groups.values())
            while pending and not stop:
                scheduled = []
                with s.transaction(write=True) as db:
                    guard(db, batch, clock())
                    for group in pending[:limit]:
                        scheduled.append(
                            [(d, _take(db, s, batch, row, clock())) for d, row in group]
                        )
                pending = pending[limit:]
                futures = [pool.submit(read, group) for group in scheduled]
                done, late = wait(
                    futures, timeout=max(0, timeout - (time.monotonic() - started))
                )
                for future in done:
                    future.result()
                if late:
                    break
                with s.transaction() as db:
                    stop = any(
                        json.loads(r["result"]).get("sufficient")
                        for r in members(db, s, batch)
                        if r["state"] == "done"
                    )
            if stop or time.monotonic() - started >= timeout:
                break
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    with s.transaction(write=True) as db:
        now = clock()
        current = validate(db, s, batch, now)
        guard(db, batch, now)
        db.execute(
            f"""UPDATE {TABLE} SET state=CASE WHEN state='active' THEN 'timeout' ELSE 'stopped' END,
            claim='',lease_until=0,updated=? WHERE {SCOPE_WHERE} AND batch_id=? AND state IN ('queued','active')""",
            (now, *s.scope, batch["batch_id"]),
        )
        rows = members(db, s, batch)
        if not all(r["state"] in FINAL for r in rows):
            raise Conflict("仍有待核对的依据")
        return merge(db, current, rows, now)


def reduce_results(rows, *, previous=(), limit=None):
    """Evidence families, not votes. Preserve both sides and all material gaps."""
    missing = []
    required = []
    candidates = list(previous)
    for row in sorted(rows, key=lambda r: r["branch"]):
        data = json.loads(row["result"])
        if row["state"] != "done" or data.get("gap"):
            missing.append(row["branch"])
            if row["required"]:
                required.append(row["branch"])
        if row["state"] != "done":
            continue
        candidates.extend(data.get("refs", ()))
    result = summarize(candidates, limit)
    return {
        **result,
        "missing": missing,
        "required": required,
        "unresolved": bool(required or result["conflict"] or not result["independent"]),
    }


def summarize(candidates, limit):
    # A document supersedes its metadata. Conflicting interpretations of the same
    # original are both visible, but can never count as two independent studies.
    by_version = {}
    for ref in candidates:
        group = by_version.setdefault(ref["revision"], {})
        strength = (
            ref.get("level") in {"document", "workspace"},
            bool(ref.get("original")),
        )
        group.setdefault(strength, {}).setdefault(ref["stance"], ref)
    references = [
        group[max(group)][stance]
        for _, group in sorted(by_version.items())
        for stance in sorted(group[max(group)])
    ]
    if limit is not None:
        rank = (
            "withdrawn",
            "correction",
            "opposes",
            "method",
            "supports",
            "mismatch",
            "clue",
            "review",
        )
        references.sort(
            key=lambda r: (
                rank.index(r["stance"]),
                not bool(r.get("parent")),
                r["revision"],
            )
        )
        del references[limit:]
    sides = {}
    for ref in references:
        if ref["stance"] in {"opposes", "supports", "method"}:
            sides.setdefault(ref["family"], set()).add(ref["stance"])
    stances = set().union(*sides.values())
    disputed = "opposes" in stances and bool(stances & {"supports", "method"})
    return {
        "independent": len(sides),
        "conflict": disputed,
        "refs": references,
    }
