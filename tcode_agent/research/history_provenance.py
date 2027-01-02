"""Resolve typed history edges for a single authorized trace. Never return excerpts here."""

from __future__ import annotations

import json
import time
from collections import deque

from . import history_access
from .decision_store import digest
from .history_findings import _INVALID, _LABEL, _root
from .history_sources import DOMAIN, Reader


def _walk(start, graph):
    seen = set(start)
    queue = deque(start)
    while queue:
        for item in graph.get(queue.popleft(), ()):
            if item not in seen:
                seen.add(item)
                queue.append(item)
    return seen


def project(db, s, focus, edges, parents, children, node, link):
    """Propagate prior revisions as stale, never silently replace one by a corrected source."""
    if not edges:
        return
    try:
        h = history_access.current(s)
    except _INVALID:
        return
    for source, target in edges:
        link(source, target)
    start = {k for source, target in edges for k in (source, target) if k[:2] == focus}
    start.update(k for k in children if k[:2] == focus)
    start.update(k for k in parents if k[:2] == focus)
    if not start:
        return
    selected = _walk(_walk(start, children), parents)
    with Reader(db, s, h, _root(), time.time()) as reader:
        for kind, key, version in sorted(selected):
            if kind == "history_source":
                row = s.one(db, "research_history_sources", "source_id=?", key, required=False)
                if not row or DOMAIN[row["kind"]] not in h["sources"]:
                    continue
                active = row["status"] == "active" and row["source_version"] == version
                if active:
                    try:
                        source = reader.read(json.loads(row["locator"]))
                        active = bool(source and source.version == version and source.ident == key)
                    except _INVALID:
                        active = False
                node(kind, key, version, _LABEL[DOMAIN[row["kind"]]], not active)
            elif kind == "history_inquiry" and h.get("inquiry"):
                from . import inquiry, inquiry_memory
                from .schema import schema_version

                if not inquiry.enabled() or schema_version(db) < 33:
                    continue
                run = s.one(db, inquiry.RUNS, "run_id=? AND generation=? AND phase<>'closed'",
                            key, h["generation"], required=False)
                if not run:
                    continue
                try:
                    step = inquiry.step(db, s, run, int(version))
                    inquiry_memory.verify(reader, json.loads(step["refs"]))
                    active = step["state"] != "withheld"
                except _INVALID:
                    active = False
                node(kind, key, version, "持续跟踪 · 依据核对", not active)
            elif kind == "history_check":
                row = s.one(db, "research_history_checks", "check_id=?", key, required=False)
                if row and json.loads(row["coverage"]).get("generation") == h["generation"]:
                    node(
                        kind,
                        key,
                        version,
                        "历史核对",
                        row["state"] == "stale" or digest(json.loads(row["refs"])) != version,
                    )
            elif kind == "history":
                row = s.one(
                    db, "research_discoveries", "kind='history' AND finding_id=?", key, required=False
                )
                if not row:
                    continue
                body = json.loads(row["body"])
                if body["generation"] == h["generation"]:
                    node(
                        kind,
                        key,
                        version,
                        "历史回顾 · 待核对",
                        row["state"] == "stale" or version != str(body.get("origin_revision", 1)),
                    )
    history_access.current(s, expected=h["generation"])
