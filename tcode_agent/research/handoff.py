"""Project-scoped review selection and immutable, non-executable copies."""

from __future__ import annotations

import json
from collections import Counter

from pydantic import Field

from .decision_materials import materials
from .decision_models import Contract, Key, Write
from .decision_schema import SCOPE_WHERE
from .decision_store import Conflict, digest, insert, prior, receipt, require_version, uid
from .handoff_archive import Entry, Selection, clean, create, mark_dependent_entries, settings, unpack
from .models import canonical_json, utc_now_iso
from .pack import ResearchPackRedactor
from .protocols import ISSUES, TASKS, stale_observation


class Choose(Contract):
    questions: list[Key] = Field(default_factory=list, max_length=50)
    experiments: list[Key] = Field(default_factory=list, max_length=50)
    originals: bool = Field(default=False, strict=True)


class Export(Choose):
    preview_digest: Key
    confirm: bool = Field(strict=True)


class Inspect(Contract):
    archive: str = Field(min_length=1, max_length=2_800_000)


class Import(Write, Inspect):
    preview_digest: Key
    confirm: bool = Field(strict=True)


class Withdraw(Write):
    digest: Key
    confirm: bool = Field(strict=True)


def _ref(*keys):
    return "ref-" + digest(keys).split(":")[-1][:32]


def _select(db, s, cmd):
    """Construct a new data projection. No conversations, config, approvals, paths or arbitrary payloads."""
    q, e = set(cmd.questions), set(cmd.experiments)
    if not q and not e:
        raise ValueError("请至少选择一个问题或实验")
    source = _ref(*s.scope)
    ref = lambda *parts: _ref(source, *parts)
    redactor = ResearchPackRedactor(max_string_chars=2000)
    entries, issues, redactions = {}, set(), 0

    def safe(value):
        nonlocal redactions
        value = str(value or "").strip()
        text = clean(value, redactor)
        if text != value:
            redactions += 1
        return text

    def item(category, key, version, title, *, refs=(), supersedes=None, readings=None, stale=False, **details):
        entries[key] = Entry(
            category=category,
            ref=key,
            version=safe(version)[:200] or "未知",
            title=safe(title),
            refs=list(dict.fromkeys(refs)),
            supersedes=supersedes,
            readings=readings or [],
            stale=stale,
            **{k: safe(v) for k, v in details.items()},
        )

    def rows(table, order="sequence"):
        return db.execute(f"SELECT * FROM {table} WHERE {SCOPE_WHERE} ORDER BY {order}", s.scope)

    inputs = materials(db, s)
    needed, protocols, datasets = set(), set(), set()
    for key in q:
        s.question(db, key)
    for key in sorted(e):
        ex = s.one(db, "research_experiments", "experiment_id=?", key)
        item(
            "experiment",
            ref("experiment", key),
            ex["hypothesis_revision"],
            ex["title"],
            detail=ex["reason"],
            when=ex["created_at"],
            limit="仅包含实验记录与判断，原环境未打包",
        )
    for row in rows("research_questions"):
        key = row["question_id"]
        if key not in q:
            continue
        version = row["revision"]
        rule = json.loads(row["revisit_when"])
        origins = json.loads(row["origin_refs"])
        needed.update(k for k in origins if k in inputs)
        conditions = [rule.get("description"), rule.get("field"), rule.get("review_at")]
        if rule.get("threshold") is not None:
            conditions.append("门槛 " + str(rule["threshold"]))
        if rule.get("groups"):
            conditions.append(
                " / ".join(f"{g['group']} 共 {g['n']}，甲 {g['a']}，乙 {g['b']}" for g in rule["groups"])
            )
        item(
            "question",
            ref("question", key, version),
            version,
            row["text"],
            detail=row["purpose"],
            when=row["created_at"],
            review=row["missing_info"],
            next_step=" · ".join(filter(None, conditions)) or "手动复核",
            refs=[ref("material", k) for k in origins if k in inputs],
            supersedes=ref("question", key, version - 1) if version > 1 else None,
        )
    for row in rows("research_plans", "confirmed_at"):
        if row["root_experiment_id"] not in e:
            continue
        plan = json.loads(row["body"])
        version = row["plan_revision"]
        rule = plan["observation"]
        refs = [ref("experiment", plan["experiment_id"])]
        for hypothesis in (plan.get("hypothesis"), plan.get("alternative")):
            if hypothesis:
                h = ref("hypothesis", hypothesis["id"], hypothesis["revision"])
                item(
                    "hypothesis",
                    h,
                    hypothesis["revision"],
                    hypothesis["statement"],
                    detail=hypothesis.get("test_plan"),
                    limit=hypothesis.get("falsification_condition"),
                )
                refs.append(h)
        direction = "≤" if rule["direction"] == "le" else "≥"
        target = "均值" if rule["statistic"] == "mean" else "差值"
        item(
            "plan",
            ref("plan", row["generation"], version),
            version,
            plan["purpose"],
            refs=refs,
            detail=(
                f"{rule['metric']} · {rule['method']} · {rule['conditions']} · {target} {direction} "
                f"{rule['threshold']} {rule['unit']} · 至少 {rule['min_repeats']} 次"
            ),
            when=row["confirmed_at"],
            next_step=plan["next_check"],
            limit=plan["stop_condition"],
        )
    for row in rows("research_protocols"):
        if row["experiment_id"] not in e:
            continue
        key = row["protocol_id"]
        protocols.add(key)
        body = json.loads(row["body"])
        predictions = [
            p["statement"]
            + " v"
            + str(p["revision"])
            + " · "
            + {"met": "达到", "missed": "未达到", "uncertain": "待定"}[p["expected"]]
            for p in body["predictions"]
        ]
        item(
            "protocol",
            ref("protocol", key),
            row["revision"],
            TASKS[body["task"]][0],
            detail=" / ".join(predictions),
            when=row["locked_at"],
            review=body["changes"],
            limit=body["stop"],
            next_step=body["next_check"],
            refs=[ref("plan", row["generation"], row["plan_revision"])],
            supersedes=ref("protocol", body["prior"]) if body["prior"] else None,
        )
    observations = [r for r in rows("research_observations") if r["protocol_id"] in protocols]
    replaced = {json.loads(row["body"])["supersedes_id"] for row in observations}
    counts = Counter()
    invalid = set(replaced)
    for row in observations:
        key = row["dataset_id"]
        datasets.add(key)
        body, result = json.loads(row["body"]), json.loads(row["result"])
        counts[row["protocol_id"]] += 1
        needed.update(body["input_ids"])
        status = result["summary"]
        unit_n = result["independent_n"]
        if stale_observation(s, row["protocol_id"], body, inputs):
            invalid.add(key)
        item(
            "statistics",
            ref("statistics", key),
            counts[row["protocol_id"]],
            row["source"],
            detail=(
                f"有效读数 {status['n']}，独立单元 {unit_n if unit_n is not None else '未知'}，"
                f"均值 {status['mean'] if status['mean'] is not None else '不可估'} {body['unit']}，"
                f"缺失 {result['missing']}，离群 {status['outliers']}"
            ),
            when=row["created_at"],
            limit="仅含统计摘要。"
            + ("描述性分析" if result["evidence"] == "descriptive" else "按登记设计估计"),
            locator=result["input_digest"],
            stale=key in invalid,
            refs=[ref("protocol", row["protocol_id"]), *[ref("material", k) for k in body["input_ids"]]],
            supersedes=ref("statistics", body["supersedes_id"]) if body["supersedes_id"] else None,
        )
    for row in rows("research_review_notes"):
        if row["kind"] not in ISSUES or row["subject"] not in e | datasets:
            continue
        note = json.loads(row["body"])
        item(
            "failure",
            ref("failure", row["note_id"]),
            1,
            note["title"],
            when=row["created_at"],
            refs=[ref("statistics" if row["subject"] in datasets else "experiment", row["subject"])],
            limit=note["condition"],
            next_step=note["retry"],
            stale=row["subject"] in invalid,
        )
    for row in rows("research_route_decisions"):
        body = json.loads(row["body"])
        eid, qid = body.get("experiment_id"), row["question_id"]
        if (eid and eid not in e) or (not eid and qid not in q):
            continue
        needed.update(body["input_ids"])
        refs = [ref("material", k) for k in body["input_ids"]]
        if eid:
            refs.append(ref("plan", row["generation"], row["plan_revision"]))
        if qid in q:
            refs.append(ref("question", qid, row["question_revision"]))
        review = body.get("review") or {}
        action = {"reject": "否决", "defer": "暂缓", "accept": "采纳建议"}.get(review.get("action"), "")
        item(
            "decision",
            ref("decision", row["decision_id"]),
            row["revision"],
            body.get("action_label"),
            detail=body.get("summary"),
            next_step=body.get("required_information") or body.get("action_label"),
            when=row["created_at"],
            review=" · ".join(filter(None, [action, review.get("reason")])),
            limit=body.get("scope"),
            refs=refs,
            stale=body["quality"] == "stale"
            or any(inputs.get(k, {}).get("stale", True) for k in body["input_ids"]),
            supersedes=ref("decision", row["supersedes_id"]) if row["supersedes_id"] else None,
        )
    needed.update(k for k, m in inputs.items() if m["experiment_id"] in e or m["question_id"] in q)
    pending = sorted(needed, reverse=True)
    while pending:
        key = pending.pop()
        material = inputs.get(key)
        if not material:
            issues.add("原始引用缺失")
            continue
        allowed = material["experiment_id"] in e or material["question_id"] in q
        if not allowed:
            # Preserve graph integrity without disclosing another question's
            # title, version, filenames, metadata or upstream dependency tree.
            item(
                "material",
                ref("material", key),
                "未选",
                "范围外的材料",
                original="reference",
                stale=True,
                limit="未选择来源所属的问题或实验，需另行核对",
            )
            redactions += 1
            continue
        batch = material.get("batch") or {}
        deps = list(material.get("depends", []))
        parent = material["supersedes_id"]
        for k in deps + ([parent] if parent else []):
            if k not in needed:
                needed.add(k)
                pending.append(k)
        readings = batch.get("values") if cmd.originals and batch.get("kind") == "measurement" else []
        reason = (material.get("source_review") or {}).get("relation")
        item(
            "material",
            ref("material", key),
            material["source_version"],
            material["source"],
            refs=[ref("material", k) for k in deps],
            when=material["captured_at"],
            locator=batch.get("sha256") or material["digest"],
            original="readings" if readings else "reference",
            readings=readings,
            detail=" · ".join(
                str(v)
                for v in (
                    batch.get("metric"),
                    batch.get("unit"),
                    batch.get("conditions"),
                    batch.get("method"),
                    material.get("field"),
                )
                if v
            ),
            review=material.get("reason")
            or {"same": "同源", "partial": "部分重叠", "unknown": "待核对", "independent": "已核对独立"}.get(
                reason, ""
            ),
            supersedes=ref("material", parent) if parent else None,
            stale=material["stale"],
        )
    for entry in entries.values():
        if set(entry.refs).difference(entries) or entry.supersedes and entry.supersedes not in entries:
            issues.add("部分版本不在选择范围或原件缺失")
            entry.refs = [v for v in entry.refs if v in entries]
            if entry.supersedes not in entries:
                entry.supersedes = None
            entry.stale = True
    if issues:
        raise Conflict("、".join(sorted(issues)) + "，请核对后再提交")
    mark_dependent_entries(entries)
    return Selection(
        source=source,
        title="研究交接",
        items=list(entries.values()),
        originals=cmd.originals,
        redactions=redactions,
    )


def _info(s, selection: Selection):
    data = selection.model_dump()
    return dict(
        selection=data,
        preview_digest=digest([s.scope, data]),
        counts=dict(Counter(i.category for i in selection.items)),
        total_readings=sum(len(i.readings) for i in selection.items),
        missing=sum(i.original == "reference" for i in selection.items),
    )


def preview(s, cmd: Choose):
    settings()
    with s.transaction(review=True) as db:
        return _info(s, _select(db, s, cmd))


def download(s, cmd: Export):
    if not cmd.confirm:
        raise ValueError("请先核对脱敏内容和范围")
    settings()
    with s.transaction(review=True) as db:
        selection = _select(db, s, cmd)
    if _info(s, selection)["preview_digest"] != cmd.preview_digest:
        raise Conflict("所选内容已变化，请重新预览")
    return create(s, selection)


def inspect(s, cmd: Inspect):
    with s.transaction():
        pass
    return _info(s, unpack(cmd.archive))


def store(s, cmd: Import):
    if not cmd.confirm:
        raise ValueError("请确认只读导入")
    require_version(0, cmd.expected_revision)
    selection = unpack(cmd.archive)
    key = digest(selection.model_dump())
    request = dict(digest=key, preview_digest=cmd.preview_digest)
    with s.transaction(write=True) as db:
        settings(importing=True)
        replay = prior(db, s.scope, cmd.operation_id, "handoff", request)
        if replay:
            if not s.one(db, "research_handoffs", "handoff_id=? AND digest=?",
                         replay["handoff_id"], key, required=False):
                raise Conflict("原副本已移除。如需重新导入，请重新预览确认")
            return replay
        if _info(s, selection)["preview_digest"] != cmd.preview_digest:
            raise Conflict("交接文件或工作区已变化，请重新预览")
        previous = s.one(db, "research_handoffs", "digest=?", key, required=False)
        if previous:
            result = dict(handoff_id=previous["handoff_id"], duplicate=True)
        else:
            handoff_id = uid("handoff")
            mapping = {entry.ref: uid("history") for entry in selection.items}
            items = [
                dict(
                    entry.model_dump(),
                    ref=mapping[entry.ref],
                    source_ref=entry.ref,
                    refs=[mapping[ref] for ref in entry.refs],
                    supersedes=mapping.get(entry.supersedes),
                )
                for entry in selection.items
            ]
            title = next(
                (i.title for i in reversed(selection.items) if i.category == "question"),
                selection.items[0].title,
            )
            value = dict(
                title=title, source=selection.source, items=items, read_only=True, format=selection.format
            )
            insert(
                db,
                "research_handoffs",
                s.scope,
                handoff_id=handoff_id,
                digest=key,
                body=canonical_json(value),
                created_at=utc_now_iso(),
            )
            result = dict(handoff_id=handoff_id, duplicate=False)
        receipt(db, s.scope, cmd.operation_id, "handoff", request, result)
        return result


def withdraw(s, key, cmd: Withdraw):
    """Remove only the receiver's selected local copy. Keep operation receipts free of content."""
    if not cmd.confirm:
        raise ValueError("请先确认移除当前课题的只读副本")
    require_version(1, cmd.expected_revision)
    request = {"handoff_id": key, "digest": cmd.digest}
    with s.transaction(write=True) as db:
        settings(importing=True)
        if replay := prior(db, s.scope, cmd.operation_id, "handoff_remove", request):
            return replay
        row = s.one(db, "research_handoffs", "handoff_id=?", key)
        if row["digest"] != cmd.digest:
            raise Conflict("待移除的交接记录已变化，请重新打开")
        db.execute(f"DELETE FROM research_handoffs WHERE {SCOPE_WHERE} AND handoff_id=? AND digest=?",
                   (*s.scope, key, cmd.digest))
        result = {"removed": True}
        receipt(db, s.scope, cmd.operation_id, "handoff_remove", request, result)
        return result


def history(s, key="", *, cursor=0):
    with s.transaction(review=True) as db:
        config = settings(importing=bool(key))
        if key:
            row = s.one(db, "research_handoffs", "handoff_id=?", key)
            return dict(
                json.loads(row["body"]), digest=row["digest"], handoff_id=key, created_at=row["created_at"]
            )
        if not config.research_pack_import_active:
            return {"import_enabled": False, "items": [], "next_cursor": None}
        rows = db.execute(
            f"SELECT sequence,handoff_id,created_at,json_extract(body,'$.title') title FROM "
            f"research_handoffs WHERE {SCOPE_WHERE} AND (?=0 OR sequence<?) ORDER BY sequence DESC LIMIT 31",
            (*s.scope, cursor, cursor),
        ).fetchall()
        return dict(
            import_enabled=config.research_pack_import_active,
            items=[dict(r) for r in rows[:30]],
            next_cursor=rows[29]["sequence"] if len(rows) > 30 else None,
        )


def search_copies(owner, project, query, limit):
    """Local history is searched only with the existing knowledge and import access."""
    from .config import load_research_settings
    from .decision_store import DecisionStore
    from .schema import schema_version

    if not load_research_settings().research_pack_import_active:
        return []
    s = DecisionStore(research_id=project, **owner)
    with s.transaction(review=True) as db:
        if schema_version(db) < 29:
            return []
        return [
            dict(row)
            for row in db.execute(
                f"SELECT handoff_id,json_extract(body,'$.title') title FROM research_handoffs WHERE {SCOPE_WHERE} "
                "AND instr(lower(body),lower(?))>0 ORDER BY sequence DESC LIMIT ?",
                (*s.scope, query, min(limit, 20)),
            )
        ]


def citation(owner, project, key):
    from .decision_store import DecisionStore

    try:
        settings(importing=True)
        data = history(DecisionStore(research_id=project, **owner), key)
    except (PermissionError, ValueError) as exc:
        raise LookupError("研究交接已不可访问") from exc
    parts = []
    for item in reversed(data["items"]):
        if item["category"] in ("question", "plan", "failure", "decision", "protocol", "material"):
            parts.append(
                " · ".join(
                    str(t)
                    for t in (
                        item["title"],
                        item["version"],
                        item["detail"],
                        item["review"],
                        item["limit"],
                        item["next_step"],
                        "待复核" if item["stale"] else "",
                    )
                    if t
                )
            )
    return {
        "title": data["title"],
        "content": "\n".join(parts)[:20000],
        "status": "historical",
        "kind": "只读交接",
        "evidence_ids": [],
        "source_revision": data["digest"],
        "source_notice": "只供核对历史。请在当前条件下重新验证，不能由此启动实验。",
    }
