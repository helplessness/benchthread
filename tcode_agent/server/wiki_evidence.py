"""Owner-only evidence inventory and recovery for the paper Wiki."""
from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import closing
import hashlib
import os
from pathlib import Path

from fastapi import HTTPException

from ..evidence import EvidenceStore, build_evidence_record
from ..evidence.presentation import abbreviate_storage_paths, present_evidence_record
from .wiki_extraction import ORIGIN, extraction_evidence_id, extraction_evidence_record
from .wiki_review import create_owned_job, track

_jobs = {}


def inventory(store, library, *, query="", status="", doc_id="", offset=0, limit=20, saved_only=False):
    result = EvidenceStore.browse(workdir=str(store.workdir), query=query, status=status, doc_id=doc_id,
                                  limit=limit, offset=offset, saved_only=saved_only)
    documents = [d for d in library._load_registry().get("documents", [])
                 if isinstance(d, dict) and d.get("doc_id") and d.get("status", "ready") == "ready"]
    result["documents"] = [
        {"doc_id": d["doc_id"], "title": d.get("title") or d["doc_id"],
         "stage": ((d.get("post_commit") or {}).get("evidence_brain") or {}).get("status", ""),
         "visual_errors": (d.get("visual_counts") or {}).get("errors", 0)}
        for d in documents]
    if doc_id and any(doc_id == d["doc_id"] for d in documents):
        try:
            raw = library.get_record(doc_id, sync_evidence=False)
            summary = raw.get("evidence_brain") or {}
            visual = raw.get("visual_artifacts") or {}
            def references(bucket, field):
                return {item.get("evidence_id") or f"paper:{item[field]}" for item in raw.get(bucket) or []
                        if isinstance(item, dict) and item.get(field)}
            chunks = references("l2_chunks", "chunk_id")
            facts = references("l2_facts", "fact_id")
            available = {}
            missing_images = 0
            for key in ("page_images", "table_images", "figure_images"):
                available[key] = 0
                for item in visual.get(key) or []:
                    target = (store.workdir / str(item.get("image_path") or "")).resolve()
                    if target.is_relative_to(store.workdir.resolve()) and target.is_file():
                        available[key] += 1
                    else:
                        missing_images += 1
            states = EvidenceStore.statuses(chunks | facts, workdir=str(store.workdir))
            active = {eid for eid, state in states.items() if state == "active"}
            result["coverage"] = {
                "pages": available["page_images"],
                "tables": available["table_images"],
                "figures": available["figure_images"],
                "errors": len(visual.get("errors") or []) + missing_images,
                "expected_pages": (raw.get("metadata") or {}).get("page_count", 0),
                "chunks": len(raw.get("l2_chunks") or []),
                "facts": len(raw.get("l2_facts") or []),
                "synced_chunks": len(chunks & active),
                "synced_facts": len(facts & active),
                "inactive": len(states) - len(active),
                "truncated": bool((chunks | facts) - states.keys()),
                "on_demand": bool(summary.get("last_on_demand_ensure")),
                "reference_only": bool(raw.get("imported_reference_only")),
            }
        except FileNotFoundError:
            result["coverage"] = {"unavailable": True}
    ids = [row["evidence_id"] for row in result["items"]]
    if ids:
        with closing(store._connect()) as db:
            slots = ",".join("?" for _ in ids)
            counts = dict(db.execute(f"SELECT evidence_id,count(*) FROM claim_evidence "
                                     f"WHERE evidence_id IN ({slots}) GROUP BY evidence_id", ids))
        for item in result["items"]:
            item["reference_count"] = counts.get(item["evidence_id"], 0)
    return result


def detail(store, eid, *, offset=0):
    item = EvidenceStore.history(eid, workdir=str(store.workdir), offset=offset)
    if not item:
        raise HTTPException(404, "证据已不存在。")
    with closing(store._connect()) as db:
        refs = [dict(row) for row in db.execute("""
            SELECT p.title, p.page_id, p.status, c.claim_id, c.statement, l.relation
              FROM claim_evidence l JOIN claims c USING(claim_id) JOIN pages p USING(page_id)
             WHERE l.evidence_id=? ORDER BY p.title, c.position
        """, (eid,))]
    item["record"] = present_evidence_record(item["record"])
    item["history"] = abbreviate_storage_paths(item["history"])
    item["references"] = refs
    return item


def diagnose(store):
    report = store.lint(persist=False)
    with closing(store._connect()) as db:
        details = {r["claim_id"]: dict(r) for r in db.execute("""
            SELECT c.claim_id, substr(c.statement,1,160) statement, p.title,
                   json_extract(c.scope_json,'$.source_doc_id') doc_id
              FROM claims c JOIN pages p USING(page_id) WHERE p.status != 'archived'
        """)}
        titles = dict(db.execute("SELECT page_id,title FROM pages"))
    for issue in report["issues"]:
        issue.update(details.get(issue.get("claim_id"), {}))
        issue.setdefault("title", titles.get(issue.get("page_id"), ""))
        if issue.get("compare_claim_ids"):
            issue["comparisons"] = [details[cid] for cid in issue["compare_claim_ids"] if cid in details]
    report["by_code"] = dict(Counter(item["code"] for item in report["issues"]))
    # One owner decision may also need a cell check. Never present those as
    # two separate tasks, but retain the unabridged diagnostic codes.
    tasks = {}
    for issue in report["issues"]:
        if issue["code"] in ("attribution_pending", "verification_issue") and issue.get("claim_id"):
            tasks.setdefault(issue["claim_id"], set()).add(issue["code"])
    for issue in report["issues"]:
        if (issue["code"] in ("attribution_pending", "verification_issue", "table_value")
                and issue.get("claim_id") in tasks):
            issue["measurement"] = True
    report["measurements"] = {
        "pending": sum("attribution_pending" in flags for flags in tasks.values()),
        "overlap": sum(len(flags) > 1 for flags in tasks.values()),
        "history": sum("attribution_pending" not in flags for flags in tasks.values()),
    }
    return report


def change_status(store, actor, body):
    reason = str(body.get("reason") or "").strip()
    revision = str(body.get("revision") or "").strip()
    eid = str(body.get("evidence_id") or "").strip()
    status = body.get("status")
    if not eid or not revision or not 1 <= len(reason) <= 500 or status not in ("active", "stale", "retracted", "superseded"):
        raise HTTPException(400, "请选择证据、目标状态并填写 1–500 字的原因。")
    try:
        record = EvidenceStore.set_status(eid, status, workdir=str(store.workdir),
                                          actor=actor, reason=reason, expected_revision=revision)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if not record:
        raise HTTPException(404, "证据已不存在。")
    return detail(store, eid)


def repair(store, library, claim_id, *, verified=None):
    result = store.claim_evidence(claim_id)
    missing = set(result["missing_evidence_ids"])
    if not missing:
        return result
    claim = result["claim"]
    scope = claim.get("scope") or {}
    doc_id = str(scope.get("source_doc_id") or "").strip()
    if not doc_id:
        docs = store.get_page(claim["page_id"]).get("source_doc_ids") or []
        if len(docs) == 1:
            doc_id = docs[0]
    fact = str(scope.get("source_fact_id") or "").strip()
    chunk = str(scope.get("source_chunk_id") or "").strip()
    locations = scope.get("provenance") or []
    if not doc_id or not (fact or chunk or locations):
        raise HTTPException(409, "缺少唯一的论文和定位。请对照原论文后重新提交来源。")
    if verified is None:
        verified = {}
    try:
        if hasattr(library, "verified_document"):
            if doc_id not in verified:
                verified[doc_id] = library.verified_document(doc_id)[0]
            raw = verified[doc_id]
            if scope.get("source_sha256") and scope["source_sha256"] != raw["sha256"]:
                raise ValueError("论文文件与引用版本不一致。")
            if (fact or chunk) and not {f"paper:{v}" for v in (fact, chunk) if v}.intersection(missing):
                raise ValueError("来源与原始证据编号不一致。")
        if fact or chunk:
            library.ensure_evidence_for_references(
                doc_id, fact_ids=[fact] if f"paper:{fact}" in missing or not chunk else [],
                chunk_ids=[chunk] if f"paper:{chunk}" in missing or not fact else [],
                **({"embed": False} if hasattr(library, "verified_document") else {}),
            )
        elif claim.get("origin") == ORIGIN:
            record = verified.get(doc_id) or library.get_record(doc_id, sync_evidence=False)
            digest = str(scope.get("source_sha256") or record.get("sha256") or "")
            if doc_id not in verified:
                with Path(record["pdf_path"]).open("rb") as stream:
                    if not digest or hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                        raise ValueError("论文文件与引用版本不一致。")
            pages = int((record.get("metadata") or {}).get("page_count") or 0)
            recovered = [extraction_evidence_record(
                doc_id, loc, record, workdir=str(store.workdir), digest=digest,
            ) for loc in locations if isinstance(loc, dict) and {"page", "locator", "quote"} <= loc.keys()
                and type(loc["page"]) is int and 1 <= loc["page"] <= pages
                and extraction_evidence_id(doc_id, loc) in missing]
            if recovered:
                EvidenceStore.upsert_many(recovered, workdir=str(store.workdir), embed=False)
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(409, str(exc) if isinstance(exc, ValueError) else "原论文在当前工作区不可用。") from exc
    refreshed = store.claim_evidence(claim_id)
    if missing == set(refreshed["missing_evidence_ids"]):
        raise HTTPException(409, "按原定位同步后仍找不到原引用，请核对论文版本。")
    return refreshed


def batch(store, library, claims):
    verified, items = {}, []
    for cid in claims:
        try:
            result = repair(store, library, cid, verified=verified)
            items.append({"claim_id": cid, "state": result["evidence_state"]})
        except HTTPException as exc:
            items.append({"claim_id": cid, "state": "failed", "reason": exc.detail})
        except Exception:
            items.append({"claim_id": cid, "state": "failed", "reason": "无法核对这条引用，请刷新后重试。"})
    return {"items": items, "complete": sum(r["state"] == "complete" for r in items)}


async def schedule(store, library, doc_id, *, visuals, actor, automatic=False):
    entry = await asyncio.to_thread(library._find_registry_entry, doc_id=doc_id) if doc_id else None
    if not entry:
        raise HTTPException(404, "当前工作区找不到该论文。")
    key = str(store.library_root), doc_id
    if key in _jobs:
        current = store.get_job(_jobs[key][0])
        if visuals and not current["payload"].get("visuals"):
            raise HTTPException(409, "该论文正在同步，请完成后再恢复图像。")
        return current
    if automatic:
        current = ((entry.get("post_commit") or {}).get("evidence_brain") or {}).get("status")
        if current != "pending":
            return None
        if os.environ.get("TCODE_PAPER_LIBRARY_BACKGROUND_EVIDENCE_SYNC", "1").lower() in {"0", "false", "no", "off"}:
            await asyncio.to_thread(library.update_post_commit_stage, doc_id, "evidence_brain", "skipped")
            return None
    job = create_owned_job(store, "wiki_evidence_sync",
                           {"doc_id": doc_id, "actor": actor, "visuals": visuals}, "等待同步证据")
    jid = job["job_id"]

    async def worker():
        try:
            store.update_job(jid, status="running", progress=.1, message="正在恢复来源图像" if visuals else "正在同步证据")
            await asyncio.to_thread(library.update_post_commit_stage, doc_id, "evidence_brain", "running")
            result = await asyncio.to_thread(library.rebuild_evidence, doc_id, visuals=visuals)
            await asyncio.to_thread(library.update_post_commit_stage, doc_id, "evidence_brain", "completed")
            message = f"同步了 {result['record_count']} 条证据"
            if result["truncated"]:
                message += "，其余引用按需同步"
            store.update_job(jid, status="completed", progress=1, message=message, result=result)
        except (Exception, asyncio.CancelledError) as exc:
            message = str(exc) if isinstance(exc, ValueError) else "证据同步未完成，请检查原文后重试。"
            store.update_job(jid, status="failed", progress=1, message=message)
            await asyncio.to_thread(library.update_post_commit_stage, doc_id, "evidence_brain", "failed", error=message)

    track(_jobs, key, store, jid, worker())
    return job


def bookmark_source(store, library, doc_id, body):
    """Save one registered passage or fact on demand, never the entire paper."""
    kind, ref = body.get("kind"), body.get("ref")
    if kind not in ("chunk", "fact") or not isinstance(ref, str) or not 1 <= len(ref) <= 450:
        raise HTTPException(400, "请选择一项段落或事实。")
    record, _ = library.verified_document(doc_id)
    id_key = kind + "_id"
    rows = [item for item in record.get("l2_" + kind + "s", [])
            if isinstance(item, dict) and item.get(id_key) == ref]
    if len(rows) != 1:
        raise HTTPException(409, "原文位置不存在或不唯一。")
    work = str(store.workdir)
    eid = "paper:" + ref
    saved = EvidenceStore.get(eid, workdir=work)
    if not saved:
        result = library.ensure_evidence_for_references(doc_id, **{kind + "_ids": [ref]}, max_references=1, embed=False)
        if (result.get(kind + "_evidence_ids") or {}).get(ref) != eid:
            raise HTTPException(409, "原记录不可用或已撤回，请先核对来源。")
        saved = EvidenceStore.get(eid, workdir=work)
    meta = saved.metadata if saved else {}
    original = meta.get("paper_" + kind) or {}
    if (not saved or saved.status != "active" or meta.get("paper_doc_id") != doc_id
            or original.get(id_key) != ref
            or any(original.get(k) != rows[0].get(k) for k in (
                ("text", "page", "table_id", "headers") if kind == "chunk"
                else ("statement", "claim", "value", "text", "fact_type", "attributes", "anchor_ids")))
            or (meta.get("asset_sha256") or {}).get(saved.source_path) != record["sha256"]):
        raise HTTPException(409, "证据和当前论文版本不一致，请先检查原文。")
    return EvidenceStore.bookmark(eid, saved=True, workdir=work, expected_source=saved.source_version)


def _citation_versions(body, limit):
    rows = body.get("sources")
    if not isinstance(rows, list) or not 1 <= len(rows) <= limit:
        raise HTTPException(400, f"请选择 1–{limit} 条来源。")
    sources = {}
    for row in rows:
        eid = row.get("id") if isinstance(row, dict) else None
        if (not isinstance(eid, str) or not 1 <= len(eid) <= 512 or eid in sources
                or not isinstance(row.get("version"), str) or not row["version"]):
            raise HTTPException(400, "来源缺少版本或被重复选择，请刷新。")
        sources[eid] = row["version"]
    return sources


def _can_cite(record):
    return bool(record.status == "active" and record.source_type in {"paper", "web", "file", "database"}
                and record.locator and record.content.strip())


def _side_sources(side, ids):
    if not side or not ids or not EvidenceStore.evidence_path(str(side)).is_file():
        return {}
    return EvidenceStore.get_many(ids, workdir=str(side))


def _snapshot_id(record):
    value = record.evidence_id + ":" + record.source_version
    return "ev-side-" + hashlib.sha256(value.encode()).hexdigest()[:32]


def answer_sources(store, body, *, side=None):
    """Explicit answer references or a page of the owner's saved sources. No sync or inference."""
    work = str(store.workdir)
    ids = body.get("ids")
    if ids is None:
        result = EvidenceStore.browse(workdir=work, saved_only=True, status="active", limit=12,
                                      query=str(body.get("query") or "")[:160],
                                      offset=max(0, min(10_000_000, int(body.get("offset") or 0))))
        ids = [i["evidence_id"] for i in result["items"]]
        total = result["total"]
    else:
        if (not isinstance(ids, list) or len(ids) > 50
                or not all(isinstance(eid, str) and 1 <= len(eid) <= 512 for eid in ids)):
            raise HTTPException(400, "每次可查看 50 条引用。")
        ids = list(dict.fromkeys(ids))
        total = len(ids)
    expanded = body.get("expand") is True
    if expanded and (len(ids) != 1 or not body.get("ids")):
        raise HTTPException(400, "每次仅展开一条引用。")
    limit = 32000 if expanded else 600
    records = EvidenceStore.get_many(ids, workdir=work)
    private = _side_sources(side, body.get("ids"))
    snapshots = {eid: _snapshot_id(r) for eid, r in private.items()
                 if eid not in records or records[eid].source_version != r.source_version}
    copies = EvidenceStore.get_many(snapshots.values(), workdir=work) if snapshots else {}
    saved = set(EvidenceStore.saved_ids([*ids, *snapshots.values()], workdir=work))
    items = []
    for eid in ids:
        target = snapshots.get(eid, eid)
        original = private.get(eid)
        if original and original.status != "active":
            continue
        pending = False
        r = records.get(eid)
        if eid in snapshots:
            r = copies.get(target)
            if r is None:
                pending, r = True, original
            elif (r.kind != "side_excerpt" or r.source_id != eid or r.content_hash != original.content_hash
                  or r.locator != original.locator or r.source_type != original.source_type
                  or r.metadata.get("source_version") != original.source_version):
                # Never substitute an unrelated project record under a colliding ID.
                continue
        if not r or r.status != "active":
            continue
        chunk = r.metadata.get("paper_chunk")
        caption = (chunk.get("title") if isinstance(chunk, dict) else "") or r.title
        text = r.content.strip()
        items.append(abbreviate_storage_paths({"id": target, "title": str(caption)[:180], "locator": r.locator[:160],
                      "excerpt": text[:limit], "truncated": len(text) > limit, "kind": r.source_type, "saved": target in saved,
                      **({"side_source_id": eid} if pending else {}),
                      "version": r.source_version, "can_cite": not pending and _can_cite(r)}))
    return {"items": items, "unavailable": len(ids)-len(items), "total": total}


def save_answer_sources(store, body, *, side=None):
    versions = _citation_versions(body, 50)
    requested = {row["id"]: row["side_source_id"] for row in body["sources"] if row.get("side_source_id")}
    if not all(isinstance(eid, str) and len(eid) <= 512 for eid in requested.values()):
        raise HTTPException(400, "无效的侧聊来源。")
    private = _side_sources(side, list(requested.values()))
    snapshots = []
    for target, original in requested.items():
        r = private.get(original)
        if not r or r.status != "active" or r.source_version != versions[target] or target != _snapshot_id(r):
            raise HTTPException(409, "侧聊来源已变化，请刷新后再收藏。")
        # Only the selected text and locator are portable. Do not copy local
        # paths, unrelated metadata, files, embeddings or a model's answer.
        snapshots.append(build_evidence_record(
            evidence_id=target, title=r.title[:180], content=r.content, kind="side_excerpt",
            source_type=r.source_type, locator=r.locator, source_id=original,
            metadata={"source_version": r.source_version, "origin": "side_excerpt"},
            defer_embedding=True,
        ))
    try:
        return EvidenceStore.bookmark_many(versions, workdir=str(store.workdir), snapshots=snapshots)
    except ValueError as e:
        raise HTTPException(409, str(e)) from e


def answer_pages(store, body):
    """Title-only search; never fetch every article or trigger a vector search."""
    term = str(body.get("query") or "").strip()[:160]
    offset = max(0, min(10_000_000, int(body.get("offset") or 0)))
    with closing(store._connect()) as db:
        rows = db.execute("""
            SELECT p.page_id,p.title,p.page_type,p.revision,coalesce(t.display_name,p.page_type) type_label
            FROM pages p LEFT JOIN entity_types t ON p.page_type=t.type_id WHERE p.status='canonical'
              AND (?='' OR instr(lower(p.title),lower(?)) OR instr(lower(p.aliases_json),lower(?)))
            ORDER BY (lower(p.title)=lower(?)) DESC, p.updated_at DESC, p.page_id
            LIMIT 21 OFFSET ?
            """, (term, term, term, term, offset)).fetchall()
    return {"items": [dict(r) for r in rows[:20]], "more": len(rows) > 20}


def propose_answer(store, actor, body):
    """Create a review-only addition; a model response is never inserted into EvidenceStore."""
    versions = _citation_versions(body, 8)
    records = EvidenceStore.get_many(versions, workdir=str(store.workdir))
    if any(eid not in records or not _can_cite(records[eid]) or records[eid].source_version != version
           for eid, version in versions.items()):
        raise HTTPException(409, "引用不可定位、已失效或有变化，请刷新后重新选择。")
    statement = body.get("statement")
    if (not isinstance(statement, str) or not 1 <= len(statement.strip()) <= 2000
            or not isinstance(body.get("page_id"), str) or type(body.get("revision")) is not int):
        raise HTTPException(400, "请指定条目并填写 1–2000 字的结论。")
    relations = {row["id"]: row.get("relation", "context_only") for row in body["sources"]}
    if not all(isinstance(rel, str) and rel in {"context_only", "supports"} for rel in relations.values()):
        raise HTTPException(400, "请选择背景引用或直接支持。")
    result = store.stage_answer_references(page_id=body["page_id"], revision=body["revision"],
        statement=statement.strip(), records=records, relations=relations, actor=actor)
    if result["status"] not in ("pending", "pending_review"):
        raise HTTPException(409, "这份建议已处理，请查看审核历史。")
    return {"proposal_id": result["proposal_id"], "status": result["status"], "statement": statement.strip()}
