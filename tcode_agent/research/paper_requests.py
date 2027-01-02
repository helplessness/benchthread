"""Scoped read-only requests. Everything sent is either fixed public terms or an admitted identifier."""

from __future__ import annotations

import asyncio
import json
import re

from ..server import research_papers as wire
from . import inquiry_branches as branches
from . import paper_evidence as facts
from .autonomy import Blocked, Quote
from .decision_schema import SCOPE_WHERE
from .decision_store import Conflict, digest
from .models import canonical_json

_PIN = {
    "openalex": ("openalex_id", "doi"),
    "semanticscholar": ("semantic_scholar_id", "doi"),
    "crossref": ("doi",),
    "pubmed": ("pmid",),
    "arxiv": ("arxiv_id",),
}


def proposal(s, gap, mode, refs, remaining):
    if gap not in facts.TOPICS or mode not in ("metadata", "document") or remaining < 1:
        return
    role = "search" if mode == "metadata" else "download"
    matches = [r for r in wire.routes(s).values() if role in r["operations"]]
    if len(matches) != 1:
        return
    route = matches[0]
    service = route["service"]
    names = route["sources"]
    if not names or any(v not in facts.SOURCES for v in names):
        return
    queries = []
    ids = []
    if mode == "metadata":
        allowed = [v for v in facts.SOURCES if v in names][:2]
        for i, value in enumerate(facts.TOPICS[gap][2:]):
            source = allowed[i % len(allowed)]
            queries.append({"source": source, "text": value})
        limit = min(
            remaining,
            sum(2 if q["source"] == "pubmed" else 1 for q in queries)
            + 1
            + (
                3 if "openalex" in allowed else 2 if "semanticscholar" in allowed else 0
            ),
        )
    else:
        allowed = ["arxiv"] if "arxiv" in names else []
        if not allowed:
            return
        for item in refs:
            code = item["ids"].get("arxiv_id")
            if (
                code
                and re.search(r"v[1-9]\d*$", code)
                and not item["original"]
                and not item["withdrawn"]
                and not item["correction"]
                and not item["review"]
                and item["stance"] == "clue"
                and code not in ids
                and facts.identifiers(item["ids"]) == item["ids"]
            ):
                ids.append(code)
        ids = ids[: min(facts.MAX_PDFS, remaining // 3)]
        if not ids:
            return
        limit = 3 * len(ids)
    return {
        "mode": mode,
        "purpose": facts.TOPICS[gap][0],
        "queries": queries,
        "identifiers": ids,
        "service": service,
        "host": route["host"],
        "route_revision": route["revision"],
        "tariff": wire.PRICE,
        "sources": allowed,
        "limit": limit,
        "citation_depth": int(bool(set(allowed) & {"openalex", "semanticscholar"})),
        "fee": 0,
        "max_candidates": facts.LIMIT,
    }


def _audit(reply, source, limit):
    audit = reply.get("audit") or {}
    rows = audit.get("requests") or []
    if (
        audit.get("version") != 1
        or audit.get("limit") != limit
        or not 1 <= len(rows) <= limit
        or any(r.get("source") != source for r in rows)
    ):
        raise ValueError("invalid audit")
    statuses = [r.get("status") for r in rows]
    if not all(type(status) is int and 100 <= status <= 599 for status in statuses):
        raise ValueError("unknown receipt")
    delay = audit.get("retry_after", 0)
    if type(delay) is not int or not 0 <= delay <= 10**9:
        raise ValueError("invalid backoff")
    if delay or 429 in statuses:
        return "rate_limited", len(rows), max(delay, 60)
    if any(n != 200 for n in statuses) or reply.get("ok") is not True:
        return "unavailable", len(rows), 0
    return "received", len(rows), 0


class Requests:
    def __init__(self, control, s, batch, branch, clock, guard):
        self.control = control
        self.s = s
        self.batch = batch
        self.branch = branch
        self.clock = clock
        self.guard = guard
        self.plan = json.loads(batch["plan"])
        self.permission = self.plan["permit"]
        self.remaining = self.permission["limit"]
        self.route = wire.routes(s).get(self.permission["service"])
        self.report = []
        self.cooling = set()
        self.stop = False
        if (
            not self.route
            or self.route["revision"] != self.permission["route_revision"]
        ):
            raise Conflict("论文服务已变化")

    def check(self):
        with self.s.transaction() as db:
            now = self.clock()
            branches.validate(db, self.s, self.batch, now, branch=self.branch)
            return self.guard(db, self.batch, now)

    def _mark(self, entry):
        with self.s.transaction(write=True) as db:
            now = self.clock()
            b = branches.validate(db, self.s, self.batch, now, branch=self.branch)
            self.guard(db, b, now)
            attempts = json.loads(b["attempts"])
            if attempts and attempts[-1]["id"] == entry["id"]:
                attempts.pop()
            attempts.append(entry)
            if sum(a["count"] for a in attempts) > self.permission["limit"]:
                raise Conflict("已到本题查询上限")
            db.execute(
                f"UPDATE {branches.BATCHES} SET attempts=? WHERE {SCOPE_WHERE} AND batch_id=?",
                (canonical_json(attempts), *self.s.scope, b["batch_id"]),
            )
            db.execute(
                f"UPDATE {branches.TABLE} SET request_id=? WHERE {SCOPE_WHERE} AND batch_id=? AND branch=?",
                (entry["id"], *self.s.scope, b["batch_id"], self.branch["branch"]),
            )

    async def _request(self, source, kind, tool, args, *, units=1):
        if self.stop or source in self.cooling:
            return
        if source not in self.permission["sources"] or not 1 <= units <= min(
            2, self.remaining
        ):
            self.report.append("limit")
            return
        artifact = kind == "artifact"
        payload = (
            {
                "sources": [source],
                "research_limit": units,
                "research_tariff": wire.PRICE,
                **args,
            }
            if not artifact
            else {}
        )
        h = self.check()
        cfg, revision, _, _ = self.control.preferences()
        if revision != self.plan["control"]:
            raise Conflict("研究设置已变化")
        quote = Quote(
            0,
            0,
            cfg.currency,
            wire.PRICE,
            model_revision=h["model_revision"],
            kind="catalog",
            requests=units,
            paper_source=source,
        )
        round_id = digest(
            [self.s.scope, self.batch["run_id"], self.batch["snapshot"], facts.METHOD]
        )
        key = digest(
            [
                round_id,
                self.batch["operation"],
                kind,
                source,
                payload if not artifact else args["output_files"],
            ]
        )
        entry = {
            "id": key,
            "source": source,
            "kind": kind,
            "count": units,
            "status": "in_flight",
            "at": self.clock(),
        }
        try:
            self.control.reserve(
                self.s.scope[2:],
                request_id=key,
                round_id=round_id,
                material="paper:" + key,
                quote=quote,
                revision=revision,
                now=self.clock(),
            )
        except Blocked as exc:
            if str(exc) == "paper_retry":
                self.cooling.add(source)
                self.report.append("rate_limited")
                return
            self.control.record_limit(
                self.s.scope[2:], revision, str(exc), quote, self.clock()
            )
            self.report.append("budget")
            self.stop = True
            return
        try:
            self._mark(entry)
            self.check()
            self.control.begin(key, quote=quote, now=self.clock())
        except Exception:
            self.control.cancel(key, now=self.clock())
            raise
        state, used, delay, reply = "unknown", units, 0, None
        try:
            if artifact:
                reply = await asyncio.wait_for(
                    wire.read_artifact(self.s, self.route, args, self.check), 35
                )
                state = "received"
            else:
                reply = await wire.call(
                    self.s, self.route, tool, payload, check=self.check
                )
                state, used, delay = _audit(reply, source, units)
        except Exception:  # noqa: BLE001 - preserve the submitted reservation across transport failures
            # Never replay a send whose final ownership or usage is ambiguous.
            self.stop = True
        finally:
            if state == "unknown":
                self.control.settle(key, now=self.clock())
            else:
                self.control.settle(
                    key,
                    tokens=0,
                    micros=0,
                    requests=used,
                    retry_after=delay,
                    now=self.clock(),
                )
            self.remaining -= used
            self._mark(
                dict(
                    entry,
                    status=state,
                    count=used,
                    retry_at=self.clock() + delay if delay else 0,
                )
            )
        self.report.append(state)
        if delay:
            self.cooling.add(source)
        if state == "received":
            return reply

    async def search(self, gap):
        hits = []
        for q in self.permission["queries"]:
            source = q["source"]
            reply = await self._request(
                source,
                "search",
                self.route["operations"]["search"],
                {"query": q["text"], "max_results": 5},
                units=2 if source == "pubmed" else 1,
            )
            if reply:
                hits.extend(
                    facts.metadata(item, source)
                    for item in reply.get("papers", [])[:5]
                    if isinstance(item, dict)
                )
        choices = sorted(facts.combine(hits), key=lambda r: facts.priority(gap, r))
        seed = next(
            (
                x
                for x in choices
                if not x["withdrawn"]
                and not x["review"]
                and not x["correction"]
                and facts.applicable(gap, x["title"] + " " + x["abstract"])
            ),
            None,
        )
        if seed:
            # Always resolve by a returned public identifier. No raw title crosses providers.
            service = next(
                (
                    v
                    for v in self.permission["sources"]
                    if v in seed["sources"]
                    and v not in self.cooling
                    and set(_PIN[v]) & seed["ids"].keys()
                ),
                None,
            )
            if service:
                key = next(k for k in _PIN[service] if k in seed["ids"])
                pin = {key: seed["ids"][key]}
                reply = await self._request(service, "verify", self.route["operations"]["resolve"], pin)
                if reply:
                    detail = facts.metadata(
                        reply.get("paper") or {}, service, edge="verified"
                    )
                    if detail and facts.same_version(seed, detail):
                        hits.append(detail)
                        if detail["withdrawn"] or detail["correction"]:
                            self.report.append("withdrawn")
                        elif (
                            service in {"openalex", "semanticscholar"} and key != "doi"
                        ):
                            for relation in ("references", "citations"):
                                reply = await self._request(
                                    service,
                                    relation,
                                    self.route["operations"]["resolve"],
                                    dict(pin, relation=relation, max_results=5),
                                    units=2
                                    if service == "openalex"
                                    and relation == "references"
                                    else 1,
                                )
                                if reply and reply.get("relation") == relation:
                                    hits.extend(
                                        facts.metadata(
                                            x,
                                            service,
                                            edge=relation,
                                            parent=seed["family"],
                                        )
                                        for x in reply.get("papers", [])[:5]
                                        if isinstance(x, dict)
                                    )
                        else:
                            self.report.append("no_edges")
                    else:
                        seed["withdrawn"] = True
                        for record in hits:
                            if record and facts.same_version(record, seed):
                                record["withdrawn"] = True
                        self.report.append("identity_changed")
        selected = sorted(facts.combine(hits), key=lambda r: facts.priority(gap, r))[
            : facts.LIMIT
        ]
        return [facts.classify(gap, item) for item in selected]

    async def documents(self, gap, refs):
        checked = []
        for code in self.permission["identifiers"]:
            if self.remaining < 3 or self.stop:
                break
            item = next(x for x in refs if x["ids"].get("arxiv_id") == code)
            reply = await self._request(
                "arxiv", "download", self.route["operations"]["download"], {"arxiv_id": code}
            )
            if not reply or not reply.get("output_files"):
                continue
            raw = await self._request("arxiv", "artifact", "read", reply, units=2)
            if raw:
                try:
                    clean = {
                        k: item[k]
                        for k in (
                            "ids",
                            "version",
                            "title",
                            "authors",
                            "year",
                            "sources",
                            "review",
                            "withdrawn",
                            "correction",
                            "edge",
                            "parent",
                            "family",
                            "revision",
                        )
                    }
                    checked.append(facts.verify_pdf(gap, clean, raw))
                except Exception:  # noqa: BLE001 - arbitrary parser errors cannot promote a document
                    self.report.append("unlocated")
        return checked

    def run(self):
        gap = self.plan["gap"]
        docs = self.permission["mode"] == "document"
        refs = asyncio.run(
            self.documents(gap, self.plan["candidates"]) if docs else self.search(gap)
        )
        self.check()
        errors = sorted(set(self.report) - {"received"})
        coverage = (
            ("partial" if errors else "verified" if docs else "abstract")
            if refs
            else (
                "unknown"
                if self.stop and "unknown" in errors
                else "limited"
                if "rate_limited" in errors
                else "unavailable"
                if errors
                else "no_match"
            )
        )
        return {
            "refs": refs,
            "coverage": coverage,
            "errors": errors,
            "gap": not refs or bool(errors),
        }
