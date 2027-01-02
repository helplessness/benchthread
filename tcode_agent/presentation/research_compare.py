"""Canonical candidates, session selections and existing research decision records."""
from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .comparison_data import HANDLE, receipts
from . import legacy_comparisons as history

RUN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def source_for(run_id):
    if HANDLE.fullmatch(validate_run(run_id)):
        return {"server_name": "tcode", "app_id": "comparison:" + run_id}
    return history.LEGACY["source"]


def _key(run_id):
    return ("intelligent-ui:results:" if HANDLE.fullmatch(validate_run(run_id))
            else history.LEGACY["decision_prefix"]) + run_id


def _type(run_id):
    return "comparison_decisions" if HANDLE.fullmatch(run_id) else history.LEGACY["decision_type"]


class ResearchCompareBlock(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, populate_by_name=True)
    type: Literal["research_compare"]
    schema_id: Literal["tcode.research-compare.v1"] = Field(alias="schema")
    run_id: str = Field(min_length=1, max_length=128)
    result_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    session_id: str = Field(min_length=1, max_length=200)
    title: str = Field(min_length=1, max_length=256)
    fallback: str = Field(max_length=512)


def normalize_compare(value):
    try:
        result = ResearchCompareBlock.model_validate(value).model_dump(by_alias=True)
        validate_run(result["run_id"])
        return result
    except ValueError:
        return None


def validate_run(run_id):
    if not isinstance(run_id, str) or not RUN.fullmatch(run_id) or ".." in run_id:
        raise ValueError("invalid_run_id")
    return run_id


def load_result(workdir, run_id, session=None, *, item_id=None):
    if HANDLE.fullmatch(validate_run(run_id)):
        result = next((row for row in receipts(session) if row["run_id"] == run_id), None)
        if result is None:
            raise ValueError("comparison_not_in_session")
        if item_id is not None:
            item = next((r for r in result["candidates"] if r["candidate_id"] == item_id), None)
            if not item:
                raise ValueError("candidate_not_found")
            return item, result["result_digest"]
        return result
    return history.project(workdir, run_id, item_id=item_id)


def compare_block(session_id, result):
    return {"type": "research_compare", "schema": "tcode.research-compare.v1", "session_id": session_id,
            "run_id": result["run_id"], "result_digest": result["result_digest"], "title": result["title"],
            "fallback": f"结果比较：{result['title']}，请在支持比较的客户端查看。"}


def _summary(result):
    return {**{k: result[k] for k in ("title", "run_id", "result_id", "result_digest")},
            "candidate_count": len(result["candidates"]), "tool": result.get("tool", "")}


def list_runs(workdir, session=None):
    from itertools import islice
    results = [_summary(r) for r in islice(receipts(session), 200)]
    for run_id in history.runs(workdir):
        if len(results) >= 200:
            break
        try:
            if not HANDLE.fullmatch(run_id):
                results.append(_summary(load_result(workdir, run_id)))
        except (OSError, ValueError, RecursionError):
            continue
    return results


def checked_result(workdir, run_id, digest, session=None):
    result = load_result(workdir, run_id, session)
    if digest != result["result_digest"]:
        raise ValueError("result_changed_reload_required")
    return result


def read_item(session, run_id, digest, item_id):
    item, current = load_result(session.workdir, run_id, session, item_id=item_id)
    if current != digest:
        raise ValueError("result_changed_reload_required")
    return item


def selection_for(session, run_id):
    from .result_selection import latest_selections
    return next((s for s in reversed(latest_selections(session.messages))
                 if s.get("source") == source_for(run_id) and s["result_id"] == run_id), None)


def decision_owner(session):
    owner = {k: str(getattr(session, k, "") or "") for k in ("tenant_id", "user_id", "workspace_id")}
    if not all(owner.values()):
        raise ValueError("owner_context_required")
    return owner


def decision_for(session, run_id):
    from ..research.experience_store import ResearchExperienceStore
    validate_run(run_id)
    item = ResearchExperienceStore.get_active_by_key(_key(run_id),
        **decision_owner(session), workdir=session.workdir)
    if item is None:
        return None
    return decision_record(item)


def decision_record(item):
    ref = next((r for r in item.artifact_refs if r.get("type") in {"comparison_decisions", history.LEGACY["decision_type"]}), {})
    return {"experience_id": item.experience_id, "revision": item.revision,
            "result_digest": ref.get("result_digest"), "decisions": ref.get("decisions", []),
            "research_id": next(iter(item.source_research_ids), ""), "occurred_at": item.occurred_at}


def decision_history(session, run_id, before_revision=0):
    from ..research.experience_store import ResearchExperienceStore
    validate_run(run_id)
    if HANDLE.fullmatch(run_id):
        load_result(session.workdir, run_id, session)
    if not isinstance(before_revision, int) or before_revision < 0:
        raise ValueError("invalid_history_cursor")
    items = ResearchExperienceStore.list_items(**decision_owner(session), workdir=session.workdir,
        experience_key=_key(run_id), before_revision=before_revision,
        include_history=True, limit=51)
    return {"records": [decision_record(item) for item in items[:50]],
            "next_before_revision": items[49].revision if len(items) > 50 else 0}


def decision_state(session, digest, run_id):
    from ..research.config import load_research_settings
    from ..research.topic_store import ResearchTopicStore
    enabled = load_research_settings().experience_projection_active
    if not enabled:
        return {"enabled": False, "record": None, "projects": []}
    record = decision_for(session, run_id)
    return {"enabled": True, "record": record, "status": "stale" if record and record["result_digest"] != digest else "current",
        "projects": [{"research_id": p.research_id, "title": p.title} for p in ResearchTopicStore.list_projects(
            **decision_owner(session), workdir=session.workdir, limit=50)]}


def save_decisions(session, run_id, digest, decisions, research_id, expected_revision):
    from ..research.config import load_research_settings
    from ..research.experience_store import ResearchExperienceStore
    from ..research.topic_store import ResearchTopicStore
    from ..research.models import utc_now_iso
    if not load_research_settings().experience_projection_active:
        raise ValueError("research_decisions_disabled")
    owner = decision_owner(session)
    result = checked_result(session.workdir, run_id, digest, session)
    offered = {c["candidate_id"]: c for c in result["candidates"]}
    if not result["actions"] or not isinstance(decisions, list) or len(decisions) > 20:
        raise ValueError("invalid_candidate_decisions")
    ids = []
    for d in decisions:
        if (not isinstance(d, dict) or set(d) != {"candidate_id", "state", "reason"}
            or not isinstance(d["candidate_id"], str) or d["candidate_id"] not in offered
            or not isinstance(d["state"], str) or d["state"] not in result["actions"]
            or not isinstance(d["reason"], str) or not d["reason"].strip() or len(d["reason"]) > 500):
            raise ValueError("invalid_candidate_decision")
        ids.append(d["candidate_id"])
    if len(ids) != len(set(ids)) or not isinstance(expected_revision, int) or expected_revision < 0:
        raise ValueError("invalid_decision_revision")
    if research_id:
        project = ResearchTopicStore.get_project(research_id, **owner, workdir=session.workdir)
        if project is None or project.status == "archived":
            raise ValueError("research_project_unavailable")
    normalized = sorted([{**d, "reason": d["reason"].strip()} for d in decisions], key=lambda d: d["candidate_id"])
    labels = result["actions"]
    summary = "用户研究决策，不代表实验验证或已启动计算。\n" + "\n".join(
        f"{d['candidate_id']}：{labels[d['state']]}。理由：{d['reason']}" for d in normalized)
    if len(summary) > 11000:
        raise ValueError("candidate_decisions_too_large")
    previous = decision_for(session, run_id)
    item, created = ResearchExperienceStore.append(**owner, workdir=session.workdir,
        kind="decision", title=f"候选研究决策 · {run_id}", summary=summary if normalized else "用户撤回本运行的全部候选决策；旧记录保留历史。",
        experience_key=_key(run_id), provenance="user_stated", outcome_status="not_validated",
        routing_state="resolved" if research_id else "unassigned", source_research_ids=[research_id] if research_id else [],
        artifact_refs=[{"type": _type(run_id), "run_id": run_id, "result_digest": digest,
                        "session_id": session.id, "decisions": normalized,
                        "source": source_for(run_id)}],
        occurred_at=previous["occurred_at"] if previous else utc_now_iso(), expected_revision=expected_revision)
    return {"experience_id": item.experience_id, "revision": item.revision, "created": created,
            "result_digest": digest, "decisions": normalized, "research_id": research_id, "occurred_at": item.occurred_at}


def save_selection(session, run_id, digest, ids, reason):
    from .result_selection import normalize_selection
    from ..types import Message
    import time
    import uuid
    result = checked_result(session.workdir, run_id, digest, session)
    if not isinstance(reason, str) or len(reason) > 2000:
        raise ValueError("invalid_selection_reason")
    offered = {c["candidate_id"]: c for c in result["candidates"]}
    if (not isinstance(ids, list) or not 1 <= len(ids) <= result["max_selection"]
            or any(not isinstance(i, str) or i not in offered for i in ids) or len(ids) != len(set(ids))):
        raise ValueError("invalid_candidate_selection")
    items = [{"item_id": i, "item_type": result["item_type"], "label": offered[i]["label"],
              "metrics": offered[i]["fields"]} for i in sorted(ids)]
    value = {"type": "result_selection", "schema": "tcode.result-selection.v1", "result_id": run_id,
             "result_digest": digest, "items": items, "source": source_for(run_id), "inputs": {"reason": reason},
             "producer": {"tool": result["tool"], "result_id": result["result_id"]} if "tool" in result else {"plugin": history.LEGACY["owner"]}}
    value["selection_key"] = hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    value = normalize_selection(value)
    if value is None:
        raise ValueError("selection_exceeds_context_limit")
    previous = selection_for(session, run_id)
    if previous and previous["selection_key"] == value["selection_key"]:
        return previous
    value.update(selected_at=time.time_ns(), event_id="selection-" + uuid.uuid4().hex)
    session.messages.append(Message(role="system", content="用户选择研究候选，详情见结构化数据；不代表已验证或已采用。",
        id=value["event_id"], content_blocks=[value], metadata={"event_type": "result_selection", "platform_event": True, "selected_at": value["selected_at"]}))
    return value


def validate_selections(selections, workdir, session=None):
    values = deepcopy(selections)
    for selection in values:
        result_id = selection.get("result_id")
        if (isinstance(result_id, str) and RUN.fullmatch(result_id) and ".." not in result_id
                and selection.get("source") == source_for(result_id)):
            try:
                checked_result(workdir, result_id, selection.get("result_digest"), session)
                selection["status"] = "current"
                if session is not None:
                    from ..research.config import load_research_settings
                    if load_research_settings().experience_projection_active:
                        decision = decision_for(session, selection["result_id"])
                        if decision:
                            selection["research_decisions"] = {**decision, "status": "current" if decision["result_digest"] == selection["result_digest"] else "stale_do_not_apply"}
            except (OSError, ValueError):
                selection["status"] = "stale_or_unavailable"
                selection["warning"] = "结果已改变或不可读取；旧选择仅作历史，不得用于当前判断，请重新打开并选择。"
    return values


def read_evidence(workdir, run_id, digest, candidate_id, reference, session=None):
    result = checked_result(workdir, run_id, digest, session)
    candidate = next((c for c in result["candidates"] if c["candidate_id"] == candidate_id), None)
    if candidate is None:
        raise ValueError("candidate_not_found")
    if reference not in candidate["sources"]:
        raise ValueError("evidence_not_bound_to_candidate")
    if not HANDLE.fullmatch(run_id):
        return history.archived_reference(workdir, run_id, reference)
    snippet = result["evidence"].get(reference)
    return {"status": "tool_snapshot" if snippet else "unverified", "reference": reference,
            "claim": {"statement": snippet} if snippet else None,
            "message": "工具返回的快照，尚未独立核验。" if snippet else "没有随结果提供原文片段。"}
