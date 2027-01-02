"""A workspace citation is a locator. A method can only come from a verified original."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from ..evidence.store import EvidenceStore, local_evidence_reads
from . import discovery_sources, history_findings, inquiry_memory
from . import paper_evidence as facts
from .decision_store import Conflict, digest
from .history_sources import Reader


def originals(db, s, h, run, now):
    packet = json.loads(run["projection"])["packet"]
    with Reader(db, s, h, history_findings._root(), now, background=True) as reader:
        return inquiry_memory.verify(reader, packet)


def check_conditions(s, h, run, gap, now):
    with s.transaction() as db:
        items = originals(db, s, h, run, now)
    sources = [item for item in items if not item.derived and item.domain == "project"]
    tracked = [item for item in sources if facts.topic([item]) == gap]
    aligned = any(
        re.search(r"同一(?:批)?(?:对象|样本|记录)|稳定配对标识|同批样本", i.text)
        and not re.search(r"不是同一|尚缺|没有|未(?:能|知)|不确定|不一致|无法", i.text)
        for i in tracked
    )
    return {
        "family_count": len({inquiry_memory.family(i) for i in tracked}),
        "alignment": "mentioned" if aligned else "unconfirmed",
        "contrary": any(item.critical for item in tracked),
        "basis": [item.ident for item in tracked],
        "gap": not tracked,
    }


def _record(s, source, gap):
    search = discovery_sources._workspace(s)
    data = search.read(source["key"])
    if (
        not data["usable"]
        or data["changed"]
        or data["content_truncated"]
        or data["content_hash"] != source["origin"]
    ):
        raise Conflict("原件或引用已变化")
    text = discovery_sources.plain(data["content"], 2000)
    title = facts.public_text(data["title"], 200)
    if not title or not facts.applicable(gap, title + " " + text):
        return
    pin = {key: source[key] for key in ("key", "origin", "signature")}
    # Summaries and wiki entries may identify a document but cannot replace its text.
    record = None
    if (
        data.get("object_type") == "evidence"
        and data.get("source_type") == "paper"
        and data.get("original_verified")
        and data.get("object_id")
    ):
        record = EvidenceStore.get(data["object_id"], workdir=s.workdir)
    handle = {}
    if record:
        mgr = search.map.manager
        doc = mgr._evidence_doc_id(record)
        raw, _, available = (
            search.map._paper_original(doc) if doc else ({}, None, False)
        )
        if available:
            handle = {
                "doc_id": doc,
                "passages": len(mgr._passages_for_evidence(record, raw)),
            }
            fields = {**(raw.get("metadata") or {}), **raw}
            parsed = facts.metadata(fields, "arxiv")
            if parsed:
                path = Path(raw["pdf_path"]).resolve()
                if path.stat().st_size <= 12 * 1024 * 1024:
                    parsed = facts.combine([parsed])[0]
                    parsed.update(sources=["workspace"], edge="library")
                    try:
                        checked = facts.verify_pdf(gap, parsed, path.read_bytes())
                        if checked["proof"] == "sha256:" + raw["sha256"]:
                            return dict(checked, original=pin, **handle)
                    except (ValueError, OSError, RuntimeError):
                        pass
    item = {
        "title": title,
        "ids": {},
        "authors": [],
        "year": None,
        "version": source["version"],
        "sources": ["workspace"],
        "edge": "library",
        "parent": "",
        "review": True,
        "withdrawn": False,
        "correction": False,
        "abstract": facts.public_text(text, 210),
        "family": source["signature"],
        "revision": source["origin"],
    }
    return dict(facts.classify(gap, item, level="summary", original=pin), **handle)


def library(s, h, gap, check):
    if "knowledge" not in h["sources"]:
        return {"refs": [], "coverage": "not_granted"}
    results = []
    with local_evidence_reads(s.workdir):
        for item in discovery_sources.local_knowledge(s, facts.TOPICS[gap][1], check):
            check()
            try:
                ref = _record(s, item, gap)
                if ref and not any(r["revision"] == ref["revision"] for r in results):
                    results.append(ref)
            except (ValueError, LookupError, OSError):
                continue
    complete = any(
        ref["stance"] in {"method", "supports", "opposes"} and ref["location"]
        for ref in results
    )
    return {
        "refs": results,
        "coverage": "original" if complete else "summary" if results else "no_match",
    }


def verify(s, h, refs):
    for ref in refs:
        pin = ref.get("original")
        if not pin:
            continue
        if "knowledge" not in h["sources"]:
            raise Conflict("知识引用已撤回")
        with local_evidence_reads(s.workdir):
            discovery_sources.verify_knowledge(s, pin)
            # The original PDF digest participates in the existing signed knowledge reference.
            raw = discovery_sources._workspace(s).read(pin["key"])
            if raw["content_hash"] != pin["origin"] or (
                ref.get("doc_id") and not raw.get("original_verified")
            ):
                raise Conflict("引用已改变")
        if ref.get("location"):
            loc = ref["location"]
            if loc["segment"] != digest([loc["page"], loc["paragraph"], loc["quote"]]):
                raise Conflict("页段校验失败")


def read_pdf(s, ref):
    """Use the already verified, workspace-owned source. Never resolve a client path."""
    if not all(ref.get(k) for k in ("original", "location", "proof", "doc_id")):
        raise LookupError()
    with local_evidence_reads(s.workdir):
        raw, _, available = discovery_sources._workspace(s).map._paper_original(
            ref["doc_id"]
        )
        if not available:
            raise Conflict("原文已失效")
        with Path(raw["pdf_path"]).resolve().open("rb") as stream:
            data = stream.read(12 * 1024 * 1024 + 1)
        if (
            len(data) > 12 * 1024 * 1024
            or ref["proof"] != "sha256:" + hashlib.sha256(data).hexdigest()
        ):
            raise Conflict("文献版本已变化")
        return data
