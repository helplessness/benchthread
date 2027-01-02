"""Publish public, bounded progress from this package's own tool results."""
import re
from typing import Any


def _text(value, *, limit=260):
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:limit]


def evidence_progress(name, result):
    if name == "enzyme_entity_resolve":
        query = _text(result.get("normalized_query"), limit=100)
        if result.get("status") != "no_match" or result.get("results") != [] or not query:
            return []
        return [{"finding": f"当前证据范围未找到“{query}”的实体记录。这是知识覆盖缺口，不能据此认定它或相关反应不存在。", "source_refs": ["$call"], "epistemic_status": "unknown"}]

    if name != "enzyme_entity_read_evidence":
        return []
    evidence = result.get("evidence")
    assertions = result.get("assertions")
    if result.get("citation_ready") is not True or not isinstance(evidence, list) or not isinstance(assertions, list):
        return []
    read_refs = {item.get("evidence_id") for item in evidence if isinstance(item, dict) and isinstance(item.get("evidence_id"), str) and _text(item.get("quote"), limit=600)}
    updates = []
    for item in assertions[:24]:
        if not isinstance(item, dict) or item.get("scope") != "public" or item.get("epistemic_kind") != "card_reported" or item.get("polarity") != "supports" or item.get("conflict_state") not in {None, "none"}:
            continue
        subject, obj = item.get("subject"), item.get("object")
        refs = item.get("evidence_ids")
        if not isinstance(subject, dict) or not isinstance(obj, dict) or not isinstance(refs, list) or not refs or not all(isinstance(ref, str) and ref in read_refs for ref in refs):
            continue
        subject_label = _text(subject.get("label"), limit=100)
        object_label = _text(obj.get("label"), limit=220)
        if not subject_label or not object_label or item.get("predicate") != "catalyzes_reported":
            continue
        object_label = re.sub(r"^RHEA:\d+\s*[｜|]\s*", "", object_label)
        text = f"已读到 {subject_label} 的已报道反应：{object_label}。这些是它的已报道能力，不是本次目标活性的证明；仍需核对它是否覆盖目标所需的全部变化。"
        updates.append({"finding": text, "source_refs": refs, "epistemic_status": "reported"})
    return updates[:2]


def _first_text(values: Any, *, limit: int = 260) -> str:
    if not isinstance(values, list):
        return ""
    for value in values:
        if isinstance(value, dict):
            value = value.get("text") or value.get("statement") or value.get("reason") or value.get("finding")
        text = _text(value, limit=limit)
        if text:
            return text
    return ""


def _stage_lines(stage_id, documents):
    lines: list[str] = []

    if "reaction" in stage_id:
        for document in documents:
            analysis = document.get("reaction_analysis") or document
            if not isinstance(analysis, dict):
                continue
            summary = _text(analysis.get("reaction_summary"))
            changes = analysis.get("net_changes")
            changes = changes if isinstance(changes, list) else []
            change_texts = [
                _text(item.get("description"))
                for item in changes[:4]
                if isinstance(item, dict) and _text(item.get("description"))
            ]
            if summary:
                lines.append(f"已明确反应：{summary}")
            if change_texts:
                lines.append("具体变化包括：" + "；".join(change_texts) + "。")
            boundary = _first_text(analysis.get("warnings")) or _first_text(analysis.get("unresolved_questions"))
            if boundary:
                lines.append(f"尚未确认：{boundary}")
            if lines:
                lines.append("对目标而言，这些变化必须被同一酶或可闭合的多步路线共同解释；只命中其中一项还不能算完整候选。")
                lines.append("以上是输入与文本证据支持的反应描述，不等同于实验验证。")
                return lines

    if "mechanism" in stage_id or "capability" in stage_id:
        for document in documents:
            hypotheses = document.get("mechanism_hypotheses") or document.get("hypotheses")
            if not isinstance(hypotheses, list):
                continue
            for item in hypotheses[:3]:
                if not isinstance(item, dict):
                    continue
                name = _text(item.get("title") or item.get("summary") or item.get("proposed_mechanism"), limit=180)
                detail = _text(item.get("proposed_mechanism") or item.get("summary"), limit=300)
                support = _first_text(item.get("supports") or item.get("fact_claims") or item.get("analogy_claims"))
                conflict = _first_text(item.get("contradictions") or item.get("counterarguments") or item.get("evidence_gaps"))
                if name:
                    sentence = f"候选假说“{name}”"
                    if detail and detail != name:
                        sentence += f"：{detail}"
                    if support:
                        sentence += f"；支持依据是{support}"
                    if conflict:
                        sentence += f"；仍有冲突或缺口：{conflict}"
                    lines.append(sentence + "。")
            gap = _first_text(document.get("global_knowledge_gaps") or document.get("knowledge_gaps"))
            if gap:
                lines.append(f"未验证边界：{gap}")
            if lines:
                lines.append("这些是待检验的机制解释，不能当作已证实的酶活性。")
                return lines

    if any(token in stage_id for token in ("screen", "candidate", "route")):
        for document in documents:
            candidates = document.get("entity_expanded_candidates") or document.get("enzyme_candidates")
            if not isinstance(candidates, list):
                continue
            ordered = sorted(candidates, key=lambda item: not (isinstance(item, dict) and item.get("candidate_role") == "primary"))
            for item in ordered[:3]:
                if not isinstance(item, dict):
                    continue
                name = _text(item.get("label") or item.get("enzyme_name") or item.get("enzyme_family"), limit=140)
                support = _text(item.get("fit_reason")) or _first_text(item.get("supports"))
                conflict = _first_text(item.get("conflicts") or item.get("contradictions") or item.get("knowledge_gaps"))
                if name:
                    role = {"primary": "单酶探索方向", "route_component": "多酶路线的局部组件", "diagnostic_control": "诊断对照", "family_hint": "家族线索", "unmatched_capability": "尚未匹配具体酶的催化能力"}.get(item.get("candidate_role"), "候选")
                    sentence = f"{role}“{name}”"
                    if support:
                        sentence += f"的入选依据是{support}"
                    if conflict:
                        sentence += f"；限制是{conflict}"
                    lines.append(sentence + "。")
            routes = document.get("routes")
            route = next((item for item in routes if isinstance(item, dict)), None) if isinstance(routes, list) else None
            if route and _text(route.get("title")):
                lines.append(f"另保留路线假说“{_text(route.get('title'))}”，其中未闭合步骤仍需验证。")
            if lines:
                lines.append("筛选的关键是区分能覆盖完整目标变化的方向和只承担局部步骤的组件，避免把局部反应相似误写成完整路线。")
                lines.append("候选排序表示证据与目标的匹配程度，不代表已经实验验证。")
                return lines

    return []


def progress(name, result, ledger, run_id, *, private):
    if private or not isinstance(result, dict):
        return []
    facts = evidence_progress(name, result)
    if facts:
        return facts
    names = result.get("committed_artifacts")
    if not isinstance(names, list) or not name.endswith("_commit") or "critical" in name:
        return []
    try:
        documents = [ledger._read_json(run_id, file, required=False) for file in names[:8]
                     if isinstance(file, str) and re.fullmatch(r"[A-Za-z0-9_-]+\.json", file)]
        lines = _stage_lines("mechanism" if "hypotheses" in name else name, [doc for doc in documents if isinstance(doc, dict)])
    except (OSError, TypeError, ValueError, KeyError):
        return []
    return [{"finding": line, "epistemic_status": "hypothesis", "source_refs": ["$call"]}
            for line in lines[:3]]
