"""Owner-only review of proposed measurements; never writes live pages."""
from __future__ import annotations

from contextlib import closing
from copy import deepcopy
import json
import re

from . import measurements, provenance
from .identity import entity_key
from .review import build_review_model
from .store import WikiConflictError, WikiValidationError


def entries(p):
    if p["trigger_kind"] not in {"paper_ingest", "paper_extraction"}:
        raise WikiValidationError("仅支持论文提案中的测量")
    review = p.get("review_model") or build_review_model(p["operations"])
    for op in review["operations"]:
        for change in op["claim_changes"]:
            claim = change.get("after") or {}
            scope = claim.get("scope") or {}
            if (change["kind"] == "added" and scope.get("schema") == measurements.SCHEMA
                    and claim.get("origin") == "configured_entity_extraction"):
                yield change["change_id"], (op["operation_index"], claim)


def select(p, ids):
    if (not isinstance(ids, list) or not 1 <= len(ids) <= 100
            or any(not isinstance(key, str) for key in ids) or len(set(ids)) != len(ids)):
        raise WikiValidationError("请选择 1–100 条不重复的新增测量")
    changes = dict(entries(p))
    if any(cid not in changes for cid in ids):
        raise WikiValidationError("请刷新提案并选择可处理的新增测量")
    return {cid: changes[cid] for cid in ids}


def annotate_pending(store, p):
    """Project live checks onto the owner review view only, not the hashed operations."""
    from tcode_agent.evidence import EvidenceStore

    if p["status"] not in ("pending_review", "deferred") or p["trigger_kind"] not in ("paper_ingest", "paper_extraction"):
        return p
    candidates = [c for _, (_, c) in entries(p) if not c["scope"].get("verification_issue")]
    if candidates:
        refs = {eid for claim in candidates for eid in claim.get("evidence_ids", [])}
        records = EvidenceStore.get_many(refs, workdir=str(store.workdir))
        for claim in candidates:
            if problem := measurements.current_issue(claim, records):
                claim["scope"] = dict(claim["scope"], verification_issue=problem)
    return p


def allowed_types(db):
    from .entity_extraction import effective_extraction
    rows = db.execute("SELECT type_id,display_name,schema_json FROM entity_types "
                      "WHERE status='approved' AND type_id NOT IN ('paper','reading') ORDER BY type_id")
    result = {}
    for kind, name, schema in rows:
        rule = effective_extraction({"type_id": kind, "schema": json.loads(schema)})
        if rule.get("enabled") and rule.get("standalone", True):
            result[kind] = name
    return result


def candidates(store, p, query="", *, doc_id=""):
    """Only expose titles/aliases from the current owner's library, never notes."""
    term = provenance.normalize(query).casefold()
    if len(term) > 200:
        raise WikiValidationError("搜索词不能超过 200 字")
    docs = {doc_id} if doc_id else set(p["trigger_doc_ids"])
    options = []
    with closing(store._connect()) as db:
        types = allowed_types(db)
        staged = set()

        def append(page, target, local):
            kind = page.get("page_type")
            if kind not in types or page.get("status") == "archived" or not page.get("canonical_key"):
                return
            labels = [page["title"], *(page.get("aliases") or [])]
            if term and not any(term in provenance.normalize(v).casefold() for v in labels):
                return
            options.append({"title": page["title"], "page_type": kind, "type_label": types[kind],
                            "pristine": page.get("origin") == "compiler" and not page.get("has_note"),
                            "aliases": labels[1:9],
                            "same_paper": local, "target": target})

        for i, op in enumerate(p["operations"]):
            if op["type"] != "upsert_page":
                continue
            page = op["page"]
            staged.add(page.get("canonical_key"))
            local = bool(docs.intersection(page.get("source_doc_ids") or []))
            if local or (term and not doc_id):
                append(page, {"operation_index": i}, local)
        if types and (term or docs):
            # Scope automatic candidates to documents in this proposal. Only
            # explicit searches can return an unrelated document's sample.
            sql = ("SELECT page_id,canonical_key,page_type,title,aliases_json,revision,source_doc_ids_json,origin,"
                   "EXISTS(SELECT 1 FROM page_user_notes n WHERE n.page_id=pages.page_id AND n.content!='') has_note "
                   "FROM pages WHERE status='canonical' AND page_type IN (SELECT value FROM json_each(?)) ")
            args = [json.dumps(list(types))]
            if not term or doc_id:
                sql += "AND EXISTS (SELECT 1 FROM json_each(source_doc_ids_json) WHERE value IN (SELECT value FROM json_each(?))) "
                args.append(json.dumps(list(docs)))
            sql += "ORDER BY updated_at DESC, page_id"
            for row in db.execute(sql, args):
                if row["canonical_key"] in staged:
                    continue
                local = bool(docs.intersection(json.loads(row["source_doc_ids_json"])))
                append({**row, "aliases": json.loads(row["aliases_json"])},
                       {"page_id": row["page_id"], "revision": row["revision"]}, local)
                if len(options) >= 120:
                    break
    options.sort(key=lambda o: (bool(term) and term != provenance.normalize(o["title"]).casefold(),
                                not o["same_paper"], "page_id" in o["target"]))
    return {"types": types, "options": options[:120 if doc_id else 60]}


def same_name(db, ops, doc_id, kind, title):
    # A previous ID-backed page may have a different canonical key.
    def matches(page):
        labels = [page.get("title"), *(page.get("aliases") or [])]
        return (page.get("page_type") == kind and doc_id in (page.get("source_doc_ids") or [])
                and any(provenance.normalize(v).casefold() == title.casefold() for v in labels))

    if any(matches(op.get("page") or {}) for op in ops):
        return True
    rows = db.execute(
        "SELECT title,aliases_json FROM pages WHERE page_type=? AND status='canonical' "
        "AND EXISTS (SELECT 1 FROM json_each(source_doc_ids_json) WHERE value=?)", (kind, doc_id),
    )
    return any(matches({"title": name, "aliases": json.loads(aliases), "page_type": kind,
                        "source_doc_ids": [doc_id]}) for name, aliases in rows)


def destination(store, db, p, target, doc_id):
    ops = p["operations"]
    if not isinstance(target, dict):
        raise WikiValidationError("请选择归属实体")
    if set(target) == {"operation_index"}:
        i = target["operation_index"]
        if type(i) is not int or not 0 <= i < len(ops) or ops[i]["type"] != "upsert_page":
            raise WikiValidationError("请选择当前提案中的实体")
        dest = ops[i]["page"]
    elif set(target) == {"page_id", "revision"} and isinstance(target["page_id"], str):
        page = store._page_in_connection(db, target["page_id"])
        if (not page or page["status"] != "canonical" or type(target["revision"]) is not int
                or target["revision"] != page["revision"]):
            raise WikiConflictError("目标页面已变化或不可用，请重新搜索")
        if any((op.get("page") or {}).get("canonical_key") == page["canonical_key"] for op in ops):
            raise WikiValidationError("目标已在提案内，请选择提案中的条目")
        p["base_revisions"][page["page_id"]] = page["revision"]
        dest = deepcopy(page)
        ops.append({"type": "upsert_page", "before": page, "page": dest})
        i = len(ops) - 1
    elif set(target) == {"title", "page_type"} and all(isinstance(s, str) for s in target.values()):
        kind = target["page_type"]
        title = provenance.normalize(target["title"])
        if not 1 <= len(title) <= 200:
            raise WikiValidationError("请输入 1–200 字的条目名称")
        key = entity_key(kind, title, doc_id=doc_id)
        if (same_name(db, ops, doc_id, kind, title)
                or any((op.get("page") or {}).get("canonical_key") == key for op in ops)
                or db.execute("SELECT 1 FROM pages WHERE canonical_key=?", (key,)).fetchone()
                or db.execute("SELECT 1 FROM meta WHERE key=?", ("merged:" + key,)).fetchone()):
            raise WikiConflictError("本篇已有同名条目，请搜索并选择已有条目")
        dest = {"canonical_key": key, "page_type": kind, "title": title, "aliases": [], "claims": [],
                "source_doc_ids": [doc_id], "origin": "configured_entity_extraction", "summary": "", "content": ""}
        ops.append({"type": "upsert_page", "page": dest})
        i = len(ops) - 1
    else:
        raise WikiValidationError("归属目标格式无效")
    if not dest.get("canonical_key") or dest.get("page_type") not in allowed_types(db) or dest.get("status") == "archived":
        raise WikiValidationError("请先批准实体类型并启用独立条目抽取")
    if dest.get("page_id"):
        row = db.execute("SELECT status,revision FROM pages WHERE page_id=?", (dest["page_id"],)).fetchone()
        if not row or row["status"] == "archived" or p["base_revisions"].get(dest["page_id"]) != row["revision"]:
            raise WikiConflictError("目标条目已变化，请刷新")
    return i, dest


def revise(store, db, p, ids, target, actor, *, correction=None, automatic=False):
    from tcode_agent.evidence import EvidenceStore

    chosen = select(p, ids)
    scopes = [claim["scope"] for _, claim in chosen.values()]
    docs = {scope.get("source_doc_id") for scope in scopes}
    labels = {scope.get("entity_name") for scope in scopes}
    if (len(docs) != 1 or not docs.issubset(p["trigger_doc_ids"]) or len(labels) != 1
            or (len(ids) > 1 and not all(labels))):
        raise WikiValidationError("批量归属只允许同篇论文中相同的原始对象")
    doc = next(iter(docs))
    ops = p["operations"]
    previous = {}
    for i, _ in chosen.values():
        previous[i] = {eid for c in ops[i]["page"]["claims"] for eid in c.get("evidence_ids", [])}
    if correction is None:
        if not all(s.get("attribution_pending") and not s.get("verification_issue") for s in scopes):
            raise WikiValidationError("只可归属待确认且数值已核实的测量")
        index, dest = destination(store, db, p, target, doc)
        previous[index] = {eid for c in dest["claims"] for eid in c.get("evidence_ids", [])}
        if len(dest["claims"]) + len(ids) > 500:
            raise WikiValidationError("目标条目将超过 500 条结论，请减少数量")
    elif len(ids) != 1 or not isinstance(correction, dict) or target is not None:
        raise WikiValidationError("请逐条核实测量，再单独确认归属")
    records = EvidenceStore.get_many({eid for _, c in chosen.values() for eid in c.get("evidence_ids", [])},
                                     workdir=str(store.workdir))
    for i, change in chosen.values():
        page = ops[i]["page"]
        claim = next(c for c in page["claims"] if c["claim_id"] == change["claim_id"])
        scope = claim["scope"]
        issue = provenance.review_problem(claim, records, provenance.claim_snapshot(p, claim))
        if issue or not claim.get("evidence_ids"):
            raise WikiConflictError(issue or "原文证据不可用，请重新提取")
        old = claim["statement"]
        if correction is not None:
            scope["verification_issue"] = measurements.current_issue(claim, records)
            check_correction(scope, correction, records[claim["evidence_ids"][0]], automatic=automatic)
        else:
            issue = measurements.source_issue(scope, records, claim["evidence_ids"])
            if issue:
                raise WikiValidationError(issue + "，请重新抽取并核实")
            if i == index or any(c["claim_id"] == claim["claim_id"] for c in dest["claims"]):
                raise WikiConflictError("目标条目已包含这条测量")
            page["claims"].remove(claim)
            dest["claims"].append(claim)
            scope.update(attribution_pending=False, entity_type=dest["page_type"],
                         entity={"title": dest["title"], "canonical_key": dest["canonical_key"]},
                         protein_key=dest["canonical_key"] if dest["page_type"] == "protein" else "")
            scope["measurement"]["entity"] = dest["title"]
        edit = scope.get("reviewed_edit") or {}
        original = edit.get("original", old) if automatic and edit.get("parent") == p["proposal_id"] else old
        scope["reviewed_edit"] = {"actor": actor, "parent": p["proposal_id"], "original": original}
        claim["statement"] = statement(scope)
        if ops[i].get("before") and not ops[i].get("generated_content") and (
                old in (page.get("content") or "") or old in (page.get("summary") or "")):
            raise WikiConflictError("原正文含此记录，请先核对已有正文")
    for index, old_ids in previous.items():
        op = ops[index]
        draft = op["page"]
        keep = set(draft.get("evidence_ids", [])) - old_ids
        draft["evidence_ids"] = sorted(keep | {eid for c in draft["claims"] for eid in c.get("evidence_ids", [])})
        if op.get("generated_content"):
            draft["content"] = store._default_content(draft.get("summary", ""), draft["claims"])
        op.pop("link_candidates", None)
    # A partial publication may leave an operation whose last deferred claim
    # was just moved. Do not show or publish an empty page update.
    review = build_review_model(ops)["operations"]
    original_count = len(ops)
    ops[:] = [op for op, entry in zip(ops, review, strict=True)
              if entry["is_new"] or entry["page_fields_changed"] or entry["claim_changes"]
              or op["type"] != "upsert_page"]
    if len(ops) > 100:
        raise WikiValidationError("本提案已达 100 个页面操作，请先审核一部分，或选择提案内的条目")
    if len(ops) != original_count:
        # Link hints address draft pages by operation index, e.g. @3.
        for op in ops:
            op.pop("link_candidates", None)
        store._attach_link_candidates(db, ops, trigger_kind=p["trigger_kind"])
        remaining = {(op.get("page") or {}).get("page_id") or op.get("page_id") for op in ops}
        p["base_revisions"] = {k: v for k, v in p["base_revisions"].items() if k in remaining}


def check_correction(scope, correction, record, *, automatic=False):
    if not scope.get("verification_issue"):
        raise WikiValidationError("仅支持核实有疑问的测量")
    if set(correction) != {"value", "unit", "metric", "condition", "error", "quote"} or any(
            not isinstance(s, str) or len(s) > 1200 for s in correction.values()):
        raise WikiValidationError("请填写原文行、指标、数值和单位")
    quote = correction["quote"].strip()
    parsed = measurements.parse_number(correction["value"], correction["error"])
    metric, unit = correction["metric"].strip(), correction["unit"].strip()
    condition = correction["condition"].strip()
    if not parsed or not quote or not 1 <= len(metric) <= 200 or len(unit) > 80 or len(condition) > 500:
        raise WikiValidationError("请核对数值格式、引文和字段长度")
    value, error = parsed
    prior_quote = scope.get("source_quote", "")
    if (scope["metrics"][0].get("unit") and not unit) or (scope.get("conditions") and not condition):
        raise WikiValidationError("请按原文订正单位与条件，不可清空后跳过核对")
    chunk = record.metadata.get("paper_chunk") or {"text": provenance.source_text(record)}
    previous = provenance.locate_chunk(scope, chunk)
    if automatic:
        if scope.get("reviewed_edit"):
            raise WikiValidationError("保留已确认的原始修订")
        if scope["measurement"].get("error") and not error:
            raise WikiValidationError("自动订正不可删除误差")
        if not previous.get("row_index"):
            old, new = measurements.text(prior_quote), measurements.text(quote)
            if (not old or measurements.text(chunk.get("text")).count(new) != 1
                    or len(new) > len(old) + 360
                    or (old in new and re.search(r"[。！？;；]|\.\s", new.replace(old, "")))
                    or (re.search(r"\brespectively\b|分别", old) and new != old)):
                raise WikiValidationError("原文并列、跨句或重复，不能自动改换引句")
            before = scope["metrics"][0]
            original = measurements.parse_number(scope["measurement"].get("raw_value", before["value"]),
                                                 scope["measurement"].get("error"))
            if (not original or not list(measurements._observed(old, value, error))
                    or not list(measurements._observed(value, original[0]))
                    or measurements.unit_key(before.get("unit")) != measurements.unit_key(unit)):
                raise WikiValidationError("正文订正不能改换主值或单位")
            if measurements.text(scope.get("conditions")) != measurements.text(condition):
                raise WikiValidationError("正文修订不可自动更改条件")
            if measurements.text(metric) in {measurements.text(unit), measurements.text(scope.get("entity_name"))}:
                raise WikiValidationError("指标名不能仅为单位或测量对象")
    # A valid value from a different sample in the same table is not a
    # correction of this observation. Keep all unedited assay metadata.
    assay = scope.get("assay")
    if assay is None or isinstance(assay, dict):
        scope["assay"] = {**(assay or {}), "reaction": condition}
    if not scope["measurement"].get("notes") or scope["measurement"]["notes"] == scope.get("conditions"):
        scope["measurement"]["notes"] = condition
    scope.update(metrics=[{**scope["metrics"][0], "metric": metric, "value": float(value), "unit": unit}],
                 source_quote=quote, conditions=condition)
    scope["measurement"].update(raw_value=value, error=error)
    location = provenance.locate_chunk(scope, chunk)
    if automatic and previous.get("value_part") and previous["value_part"] != location.get("value_part"):
        raise WikiValidationError("自动订正不能改换同一单元格内的另一项读数")
    if any(previous.get(k) and location.get(k) != previous[k] for k in ("row_index", "column_index")):
        raise WikiValidationError("请在原测量所在的行列中核实，不能换成其他单元格")
    old, new = measurements.text(prior_quote), measurements.text(quote)
    if not previous.get("row_index") and old not in new and new not in old:
        raise WikiValidationError("订正不能替换为其他引文，请核对或重新抽取")
    issue = measurements.verify(scope, chunk, location)
    if issue:
        raise WikiValidationError(issue + "，请按原文订正或重新提取")
    lines = [quote, location.get("header", "")] if location.get("column_index") else [quote]
    if ((not scope.get("attribution_pending") or measurements.mentions(scope.get("entity_name"), prior_quote))
            and not any(measurements.mentions(scope.get("entity_name"), line) for line in lines)):
        raise WikiValidationError("引文中没有原始对象，请核对该行")
    scope["provenance"] = [{**{k: v for k, v in location.items() if k not in {"row", "headers"}},
                            "locator": f"表格 {chunk['table_id']}" if chunk.get("table_id") else "正文",
                            "quote": quote}]
    scope.pop("verification_issue", None)


def statement(scope):
    metric = scope["metrics"][0]
    title = scope["entity"]["title"]
    value = scope["measurement"].get("raw_value", metric["value"])
    error = scope["measurement"].get("error")
    reading = f"{value} ± {error}" if error else value
    text = f"{title} {metric['metric']} = {reading} {metric.get('unit') or ''}".strip()
    return text + (f"（{scope['conditions']}）" if scope.get("conditions") else "")
