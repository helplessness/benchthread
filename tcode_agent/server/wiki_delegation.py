"""One deliberate action on one exact draft. No standing write authority."""
import asyncio

from . import wiki_review as review


def _supported(vote):
    if vote.get("source") != "agent":
        return False
    if vote.get("risk") == "low":
        return vote.get("agent_risk", "low") == "low"
    # This downgrade was added by the server. A matching reason alone is
    # never sufficient; the original positive vote must also be recorded.
    return (vote.get("risk") == "medium" and vote.get("agent_risk") == "low"
            and vote.get("reason", "").startswith("需人工核对非逐字摘录或变更。 "))


def decisions(store, proposal, review_result):
    """Rebuild the evidence packet: no trust in client selections or stale votes."""
    fresh = review.inputs(store, proposal)
    identities = {i["key"] for i in store.review_identities(proposal)}
    conflicts = {g["claim"]["claim_id"] for g in proposal.get("source_review", {}).get("conflicts", [])}
    for op in proposal["review_model"]["operations"]:
        idx = op["operation_index"]
        page = proposal["operations"][idx]["page"]
        for change in op["claim_changes"]:
            cid = change["change_id"]
            vote = review_result["items"].get(cid, {})
            data, issue, literal = fresh[cid]
            claim = change.get("after") or {}
            reason = _hold_reason(
                data, issue, literal, vote, change, claim,
                page.get("canonical_key") in identities, change["claim_key"] in conflicts)
            if (reason and data.get("noise") == reason and vote.get("source") == "rule"
                    and vote.get("hash") == review._vote_hash(data, issue, literal)):
                change = {**change, "ignore_noise": True}
            if not reason and len(data["anchors"]) == 1:
                anchor = data["anchors"][0]
                scope = dict(data["scope"])
                if anchor.get("source_ref"):
                    scope["review_source"] = {key: anchor[key] for key in ("source_ref", "source_version", "chunk_id")}
                change = {**change, "after": {**claim, "scope": scope}}
            yield idx, change, reason


def _hold_reason(data, issue, literal, vote, change, claim, duplicate, conflict):
    if change["kind"] != "added":
        return "保留已有结论"
    if duplicate or conflict:
        return "实体尚未唯一确定" if duplicate else "来源版本有分歧"
    if issue:
        return issue
    if data.get("background") or claim.get("origin") not in {"paper_library", "configured_entity_extraction"}:
        return "不是可直接验证的原文结论"
    if vote.get("hash") != review._vote_hash(data, issue, literal):
        return "原文或判断已变化"
    if not _supported(vote):
        if vote.get("reason", "").startswith("需人工核对非逐字摘录或变更。"):
            return "转述尚未核实"
        return vote.get("reason") or "未获得明确判断"
    links = claim.get("evidence_links", [])
    context = any(link.get("relation") == "context_only" for link in links)
    if context and (claim.get("origin") != "configured_entity_extraction"
                    or len(links) != 1 or len(claim.get("evidence_ids", [])) != 1
                    or not data["scope"].get("source_quote")
                    or not any(a.get("quote_match") for a in data["anchors"])):
        return "背景资料不足以支持结论"
    if (not data["source"] or not any(s.strip() for s in data["source"])
            or any(a.get("issue") for a in data["anchors"])
            or any(link.get("relation") not in {"supports", "context_only"} for link in links)
            or data["scope"].get("verification_issue") or data["scope"].get("attribution_pending")
            or claim.get("support_status") in {"stale", "conflicting", "retracted", "unsupported"}):
        return "原文未唯一定位或证据不一致"
    from .paper_wiki_loader import paper_wiki_module
    normalize = paper_wiki_module().provenance.citation_text
    if not literal and not data["scope"].get("source_quote") and not any(
            normalize(data["statement"]) in text for text in data["source"]):
        return "缺少可定位的原文摘录"
    return ""


async def _review(store, p, jid, actor):
    async with review.LIMIT:
        result = await review.run(store, p, jid, actor, delegated=True)
        if any(v.get("risk") == "unknown" for v in result["items"].values()):
            # Retry only missing votes; a service outage is not an editorial decision.
            retry = await review.run(store, p, jid, actor, delegated=True)
            if any(v.get("risk") == "unknown" for v in retry["items"].values()):
                raise TimeoutError("审核服务没有返回完整判断，已保留结果")
            retry["calls"] += result["calls"]
            retry["tokens"] += result["tokens"]
            return retry
        return result


async def execute(store, library, p, jid, actor, policy, shared):
    from . import wiki_review_process, wiki_service
    from .paper_wiki_loader import paper_wiki_module

    store.update_job(jid, status="running", progress=0, message="核验证据和已完成的判断")
    votes = await _review(store, p, jid, actor)
    cached, calls = votes["cached"], votes["calls"]
    # process() acquires its own model slot. Holding LIMIT across both calls
    # would deadlock when two proposals run at the same time.
    processed = await wiki_review_process.process(store, library, p, jid, actor, policy, votes, delegated=True)
    if processed["unchanged"]:
        return {"proposal_id": p["proposal_id"], "unchanged": True, "published": 0, "held": 0, "remaining": 0,
                "remaining_proposal_id": p["validation"].get("remainder", {}).get("id", "")}
    if processed["proposal_id"] != p["proposal_id"]:
        p = await asyncio.to_thread(store.get_proposal, processed["proposal_id"])
        votes = await _review(store, p, jid, actor)
        calls += votes["calls"]
    store.update_job(jid, status="running", progress=0, message="复验证据和条目版本",
                     result={"proposal_id": p["proposal_id"]})
    plan = await asyncio.to_thread(lambda: list(decisions(store, p, votes)))
    batch = store.delegated_publication(p, jid, actor, policy, shared)
    wiki = paper_wiki_module()
    batch.begin()
    stopped = False
    try:
        for index, change, reason in plan:
            if reason:
                more = processed.get("rejected", {}).get(change["claim_key"])
                if more and reason.startswith("测量待核实") and not more.startswith(reason.split("：")[-1]):
                    reason += "；订正未通过：" + more
                batch.hold(change, reason)
                continue
            pending = asyncio.create_task(asyncio.to_thread(batch.publish, index, change))
            try:
                await asyncio.shield(pending)
            except asyncio.CancelledError:
                # A worker thread cannot be cancelled; wait for COMMIT/ROLLBACK.
                await asyncio.gather(pending, return_exceptions=True)
                raise
            except wiki.WikiValidationError as exc:
                batch.hold(change, str(exc))
    except BaseException:
        stopped = True
        raise
    finally:
        store.update_job(jid, status="running", progress=1, message="保存审核记录",
                         result=store.get_job(jid)["result"])
        result = await asyncio.to_thread(batch.finish, stopped=stopped)
        if result["published"]:
            wiki_service._schedule_paper_wiki_vector_rebuild(store, actor=actor)
    return {**result, "cached": cached, "calls": calls + processed["calls"],
            "fixed": processed["applied"], "failed_groups": processed["failed"],
            "resolved_versions": processed.get("resolved", 0)}
