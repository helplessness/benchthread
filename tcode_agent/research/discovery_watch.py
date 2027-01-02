"""One bounded source check per eligible research scope. All provider I/O is outside database locks."""

from __future__ import annotations

import httpx

from . import discovery_sources as sources
from .autonomy import Blocked, LIMIT_REASONS, Quote, next_check
from .decision_store import Conflict, digest, uid
from .discovery import DAY, _access, _active, _commit, _prior_signatures, _read, _records, _save
from .discovery_match import combine


def _claim(s, now):
    with s.transaction(review=True) as db:
        state = _read(db, s)
        if not state["config"] or (state["last_check"] and now < state["last_check"] + DAY):
            return
    access = _access(s, True)
    cfg, project, control = access["cfg"], access["project"], access["control"]
    with control.db() as db:
        last = control.last_request(db, s.scope[2:])
    if access["identity"] != state["binding"] or next_check(cfg, now, last, project) != now:
        return
    if all(
        c["last"] and now < c["last"] + state["config"][qid]["days"] * DAY for qid, c in state["cursor"].items()
    ):
        return
    with s.transaction(write=True) as db:
        state = _read(db, s)
        if access["identity"] != state["binding"] or (state["last_check"] and now < state["last_check"] + DAY):
            return
        options = []
        for qid, cfg in state["config"].items():
            cursor = state["cursor"][qid]
            if cursor["last"] and now < cursor["last"] + cfg["days"] * DAY:
                continue
            q = s.question(db, qid)
            if q["content_revision"] == cfg["content"] and q["tracking_state"] == "tracking":
                options.append((cursor["last"], qid))
        if not options:
            return
        _, qid = min(options)
        q, watch, cur = s.question(db, qid), state["config"][qid], state["cursor"][qid]
        _active(db, s, q, auto=True)
        ticket = uid("check")
        cur.update(ticket=ticket, last=now, status="checking", stats={})
        state["last_check"] = now
        _save(db, s, state)
        return dict(ticket=ticket, qid=qid, watch=watch, access=access, revision=q["revision"])


def _current(db, s, claim, now):
    state = _read(db, s)
    qid = claim["qid"]
    cursor = state["cursor"].get(qid, {})
    if cursor.get("ticket") != claim["ticket"] or state["config"].get(qid) != claim["watch"]:
        raise Blocked("revoked")
    q = s.question(db, qid)
    _active(db, s, q, auto=True)
    access = _access(s, True)
    cfg = access["cfg"]
    if (
        access["identity"] != state["binding"]
        or claim["access"]["revision"] != access["revision"]
        or q["revision"] != claim["revision"]
        or not 0 <= now - cursor["last"] < 120
        or next_check(cfg, now, 0, access["project"]) != now
    ):
        raise Blocked("revoked")
    return state, q, cursor


def _feed(s, claim, clock):
    access = claim["access"]
    control, category = access["control"], claim["watch"]["category"]
    quote = Quote(0, 0, access["cfg"].currency, "arxiv-atom/1", model_revision=access["model"], kind="catalog")
    key = claim["ticket"]
    with sources.slot(control, clock()):
        try:
            control.reserve(
                s.scope[2:],
                request_id=key,
                round_id=key,
                material=digest(["atom", category, int(clock() // DAY)]),
                quote=quote,
                revision=access["revision"],
                now=clock(),
            )
        except Blocked as exc:
            if str(exc) in LIMIT_REASONS:
                control.record_limit(s.scope[2:], access["revision"], str(exc), quote, clock())
            raise
        try:
            with s.transaction(write=True) as db:
                _current(db, s, claim, clock())
                control.begin(key, quote=quote, now=clock())
        except BaseException:
            control.cancel(key, now=clock())
            raise
        try:
            return sources.feed(category)
        finally:
            control.settle(key, tokens=0, micros=0, now=clock())


def _compare(s, claim, clock):
    def valid():
        with s.transaction() as db:
            _current(db, s, claim, clock())

    with s.transaction() as db:
        _, q, cursor = _current(db, s, claim, clock())
        rows, _ = _records(db, s, q)
        prior = _prior_signatures(db, s, q)
    anchors = [rows[k] for k in cursor["anchors"] if k in rows]
    if not anchors:
        raise Blocked("missing_anchor")
    incoming = list(rows.values())
    warning = ""
    if claim["watch"]["workspace"]:
        valid()
        incoming.extend(sources.local_knowledge(s, q["text"], valid))
    if claim["watch"]["category"]:
        valid()
        try:
            incoming.extend(_feed(s, claim, clock))
        except (httpx.HTTPError, ValueError, OSError) as exc:
            # Preserve useful local work on a public-feed outage. Never fetch from a second URL.
            warning = (
                "limited" if isinstance(exc, Blocked) and str(exc) in LIMIT_REASONS else "source_unavailable"
            )
    candidates, stats = combine(
        q["text"], anchors, incoming, known=cursor["known"], prior=prior, turn=cursor["turn"]
    )
    with s.transaction(write=True) as db:
        state, q, cursor = _current(db, s, claim, clock())
        current, _ = _records(db, s, q)
        for item in candidates:
            for source in item["sources"]:
                if source["domain"] == "workspace":
                    sources.verify_knowledge(s, source)
                elif source["domain"] == "project":
                    if current.get(source["key"], {}).get("signature") != source["signature"]:
                        raise Blocked("missing_anchor")
        proposed = _commit(db, s, q, candidates, claim["watch"]["scope_id"])
        cursor.update(turn=cursor["turn"] + 1, status=warning or "checked", stats=stats)
        cursor.pop("ticket")
        _save(db, s, state)
        return dict(status=cursor["status"], created=proposed, stats=stats)


def run(s, clock):
    claim = None
    try:
        claim = _claim(s, clock())
        if claim:
            return _compare(s, claim, clock)
    except (Conflict, PermissionError, LookupError, ValueError, OSError) as exc:
        if claim:
            with s.transaction(write=True) as db:
                state = _read(db, s)
                c = state["cursor"].get(claim["qid"], {})
                if c.get("ticket") == claim["ticket"]:
                    c.pop("ticket")
                    c.update(status="missing_anchor" if str(exc) == "missing_anchor" else "interrupted")
                    _save(db, s, state)
    return dict(status="skipped", created=[])
