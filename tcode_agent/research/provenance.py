"""Typed, versioned evidence edges. Source objects stay in their own stores.

The index is a way to find consumers, never an authority to read another project or
to execute something. Old decisions retain the material snapshot used at the time.
"""

from __future__ import annotations

import json
from collections import defaultdict, deque
from typing import Literal

from pydantic import Field

from .decision_models import Key, Write
from .decision_schema import SCOPE_WHERE
from .decision_store import Conflict, digest, insert, prior, receipt, require_version
from .models import utc_now_iso
from .notifications import record_change
from .schema import schema_version

RELATIONS = {
    "same": "同一原始观察",
    "partial": "部分重叠",
    "independent": "已核对独立",
    "unknown": "关系待核对",
}
USES = {
    "review": "综述引用",
    "database": "数据库转录",
    "computation": "重新计算",
    "sample": "采集单元核对",
    "original": "原始记录",
    "citation": "参考出处",
}
DEPENDENCIES = "research_dependencies"


class VerifySource(Write):
    input_id: Key
    source_id: Key
    relation: Literal["same", "partial", "independent", "unknown"]
    purpose: Literal["review", "database", "computation", "sample", "original", "citation"]
    confirm: bool = Field(default=False, strict=True)


class CiteFinding(Write):
    finding_id: Key
    source_type: Literal["input", "decision", "dataset"]
    source_id: Key
    source_version: Key
    confirm: bool = Field(default=False, strict=True)


def edge(db, s, source, consumer, relation, purpose, *, manual=False):
    """Only called after resolving the referenced objects using the same scoped connection."""
    insert(
        db,
        DEPENDENCIES,
        s.scope,
        source_type=source[0],
        source_id=source[1],
        source_version=str(source[2]),
        consumer_type=consumer[0],
        consumer_id=consumer[1],
        consumer_version=str(consumer[2]),
        relation=relation,
        purpose=purpose,
        actor=s.user_id if manual else "system",
        created_at=utc_now_iso(),
    )


def index_inputs(db, s, inputs, consumer, purpose="依据"):
    ids = set(inputs)
    if not ids:
        return
    for start in range(0, len(ids), 500):
        chunk = sorted(ids)[start : start + 500]
        slots = ",".join("?" for _ in chunk)
        for row in db.execute(
            f"SELECT input_id,source_version FROM research_decision_inputs WHERE {SCOPE_WHERE} "
            f"AND input_id IN ({slots}) ORDER BY sequence",
            (*s.scope, *chunk),
        ):
            edge(db, s, ("input", *row), consumer, "depends", purpose)


def _manual(db, s):
    rows = db.execute(
        f"SELECT * FROM {DEPENDENCIES} WHERE {SCOPE_WHERE} AND consumer_type='review' ORDER BY sequence",
        s.scope,
    )
    return {row["consumer_id"]: dict(row) for row in rows}


def _common(a, b):
    left, right = a.get("batch") or {}, b.get("batch") or {}
    if a["origin"] == b["origin"]:
        return "same"
    if left.get("sha256") and left["sha256"] == right.get("sha256"):
        return "copy"
    if a.get("sample_id") and a["sample_id"] == b.get("sample_id"):
        return "partial"
    return ""


def apply_reviews(db, s, data):
    """Project only the latest explicit review; recompute from raw records on every live read."""
    if not data or schema_version(db) < 29:
        return
    for key, edge_row in _manual(db, s).items():
        if key not in data:
            continue
        target, parent_id = data[key], edge_row["source_id"]
        parent = data.get(parent_id)
        relation = edge_row["relation"]
        target["source_review"] = {
            "revision": int(edge_row["consumer_version"]),
            "source_id": parent_id,
            "source_version": edge_row["source_version"],
            "relation": relation,
            "purpose": edge_row["purpose"],
            "reviewed_at": edge_row["created_at"],
            "reviewer": "本人核对",
        }
        if not parent or parent["source_version"] != edge_row["source_version"]:
            target["source_issue"] = "missing"
        if relation != "independent":
            target["independent"] = False
            target["depends"] = sorted(set([*target["depends"], parent_id]))
        elif parent and _common(target, parent):
            target["source_issue"] = "conflict"
    # Kahn traversal, including old explicitly recorded links. A damaged cycle and
    # its consumers are uncertain, never implicitly promoted to independent evidence.
    pending, outgoing = {}, defaultdict(set)
    for key, item in data.items():
        deps = set(item.get("depends", []))
        pending[key] = len(deps.intersection(data))
        if deps.difference(data):
            item["source_issue"] = "missing"
        for parent in deps:
            outgoing[parent].add(key)
    ready = deque(key for key, count in pending.items() if not count)
    while ready:
        key = ready.popleft()
        record = data[key]
        links = record.get("depends") or []
        if any(data.get(p, {}).get("source_issue") for p in links):
            record.setdefault("source_issue", "upstream")
        reviewed = record.get("source_review")
        upstream = sorted(data[p]["review_digest"] for p in links if p in data and "review_digest" in data[p])
        if reviewed or upstream:
            record["review_digest"] = digest([reviewed, upstream])
        if reviewed and reviewed["relation"] == "same" and reviewed["source_id"] in data:
            record["origin"] = data[reviewed["source_id"]]["origin"]
        for child in outgoing[key]:
            pending[child] -= 1
            if pending[child] == 0:
                ready.append(child)
    for key, count in pending.items():
        if count:
            data[key]["source_issue"] = "cycle"


def snapshot(records):
    return {
        r["input_id"]: {key: r.get(key) for key in ("origin", "independent", "review_digest")}
        for r in records
        if r.get("review_digest")
    }


def _require(s):
    from .decision_service import DecisionService

    DecisionService(**s.owner, research_id=s.research_id).require()


def verify(s, cmd: VerifySource):
    from .decision_materials import _affected, materials

    _require(s)
    if not cmd.confirm or cmd.input_id == cmd.source_id:
        raise ValueError("请核对两份不同的材料")
    request = cmd.model_dump()
    with s.transaction(write=True) as db:
        replay = prior(db, s.scope, cmd.operation_id, "source_review", request)
        if replay:
            return replay
        data = materials(db, s)
        left, right = data.get(cmd.input_id), data.get(cmd.source_id)
        if (
            not left
            or not right
            or any(m.get("stale") or m["source_type"] == "withdraw" for m in (left, right))
        ):
            raise Conflict("材料缺失或已更正，请核对最新版本")
        old = left.get("source_review") or {}
        require_version(old.get("revision", 0), cmd.expected_revision)
        if cmd.relation == "independent":
            raw = s.one(db, "research_decision_inputs", "input_id=?", cmd.input_id)
            from .decision_materials import unpack

            raw = unpack(raw)
            if (
                cmd.purpose not in {"original", "sample"}
                or _common(raw, right)
                or cmd.source_id in raw.get("depends", [])
                or raw["source_type"] == "reference"
            ):
                raise Conflict("原件、采集单元或依赖重叠，请核对后再判断独立性")
        if all(old.get(k) == request[k] for k in ("source_id", "relation", "purpose")):
            result = dict(revision=old["revision"], invalidated=[], duplicate=True)
        else:
            revision = cmd.expected_revision + 1
            edge(
                db,
                s,
                ("input", cmd.source_id, right["source_version"]),
                ("review", cmd.input_id, revision),
                cmd.relation,
                cmd.purpose,
                manual=True,
            )
            fresh = materials(db, s)
            if fresh[cmd.input_id].get("source_issue"):
                raise Conflict("这条关系会形成循环或引用不可核实的原件")
            changed = {
                key for key, row in fresh.items() if row.get("review_digest") != data[key].get("review_digest")
            }
            invalidated = _affected(db, s, changed, "来源关系有新核对记录。")
            result = dict(revision=revision, invalidated=invalidated, duplicate=False)
            record_change(
                db,
                s,
                subject_id=cmd.input_id,
                subject_type="source_review",
                event_id=cmd.operation_id,
                kind="source_reviewed",
                refs=[cmd.source_id],
            )
        receipt(db, s.scope, cmd.operation_id, "source_review", request, result)
        return result


def _records(db, s, data, *, verify_files=False, focus=None):
    """Build a scoped historical view on demand, including pre-index rows from v28."""
    nodes, children, parents = {}, defaultdict(set), defaultdict(set)
    stale = set()

    def node(kind, key, version, title, invalid=False):
        ref = (kind, key, str(version))
        nodes[ref] = dict(type=kind, key=key, version=str(version), title=title)
        if invalid:
            stale.add(ref)
        return ref

    def link(source, target):
        children[source].add(target)
        parents[target].add(source)

    def rows(table, columns):
        return db.execute(f"SELECT {columns} FROM {table} WHERE {SCOPE_WHERE}", s.scope)

    for key, item in data.items():
        current = node("input", key, item["source_version"], item["source"], item["stale"])
        for parent in item["depends"]:
            link(("input", parent, data.get(parent, {}).get("source_version", "")), current)
    for key, version, body in rows("research_route_decisions", "decision_id,revision,body"):
        details = json.loads(body)
        current = node("decision", key, version, details.get("summary", ""), details.get("quality") == "stale")
        for parent in details.get("input_ids", []):
            link(("input", parent, data.get(parent, {}).get("source_version", "")), current)
    for row in rows("research_findings", "finding_id,current_revision,statement,status"):
        node("finding", *row[:3], row[3] in {"withdrawn", "retracted", "superseded"})
    if focus:
        for row in rows("research_questions", "question_id,revision,text"):
            node("question", *row)
        for row in rows("research_hypotheses", "hypothesis_id,revision,statement"):
            node("hypothesis", *row)
    for row in rows("research_experiments", "experiment_id,hypothesis_revision,title"):
        node("experiment", *row)
    for row in rows("research_protocols", "protocol_id,revision,body"):
        node("protocol", row[0], row[1], json.loads(row[2])["purpose"])
    replaced = set()
    from .protocols import stale_observation

    for row in rows(
        "research_observations",
        "dataset_id,source,json_extract(body,'$.supersedes_id'),"
        "row_number() OVER(PARTITION BY protocol_id ORDER BY sequence),protocol_id,body",
    ):
        node(
            "dataset",
            row[0],
            row[3],
            row[1],
            stale_observation(s, row[4], json.loads(row[5]), data, verify_files=verify_files),
        )
        if row[2]:
            replaced.add(row[2])
    history_edges = []
    for item in rows(
        DEPENDENCIES, "source_type,source_id,source_version,consumer_type,consumer_id,consumer_version,relation"
    ):
        if item[3] == "review":
            continue  # Latest reviews were projected in materials(), including verified non-dependencies.
        if item[0].startswith("history") or item[3].startswith("history"):
            if focus:
                history_edges.append((tuple(item[:3]), tuple(item[3:6])))
            continue
        link(tuple(item[:3]), tuple(item[3:6]))
    for row in rows("research_plans", "continuation_id,plan_revision,root_experiment_id,body"):
        plan = node("plan", row[0], row[1], json.loads(row[3])["purpose"])
        link(("experiment", row[2], str(json.loads(row[3])["hypothesis_revision"])), plan)
    if history_edges and schema_version(db) >= 30:
        from . import history_provenance
        history_provenance.project(db, s, focus, history_edges, parents, children, node, link)
    stale.update(node_id for node_id in nodes if node_id[0] == "dataset" and node_id[1] in replaced)
    stale.update(set(children).difference(nodes))
    pending = list(stale)
    while pending:
        for item in children[pending.pop()]:
            if item not in stale:
                stale.add(item)
                pending.append(item)
    for ref, item in nodes.items():
        item["stale"] = ref in stale
    return nodes, parents, children


def _closure(start, edges, nodes):
    seen, queue, result = {start}, deque([start]), []
    while queue:
        for ref in sorted(edges[queue.popleft()]):
            if ref in seen:
                continue
            seen.add(ref)
            queue.append(ref)
            if ref in nodes:
                result.append(nodes[ref])
            else:
                result.append(dict(type="unknown", key="", version="", title="原件不可核实", stale=True))
    return result


def trace(s, source_id, *, kind="input", offset=0, version=''):
    from .decision_materials import materials
    from .config import load_research_settings

    with s.transaction(review=True) as db:
        data = materials(db, s)
        nodes, parents, children = _records(db, s, data, verify_files=True, focus=(kind, source_id))
        choices = [k for k in nodes if k[:2] == (kind, source_id) and (not version or k[2] == version)]
        ref = next((k for k in reversed(choices) if not nodes[k]["stale"]), choices[-1] if choices else None)
        if not ref:
            raise LookupError("未找到该版本的材料")
        origins, consumers = _closure(ref, parents, nodes), _closure(ref, children, nodes)
        item = data.get(source_id, {})
        matches = []
        if kind == "input":
            for k, candidate in data.items():
                if k == source_id or candidate["source_type"] == "withdraw":
                    continue
                common = _common(item, candidate)
                if common:
                    matches.append(dict(input_id=k, source=candidate["source"], relation=common))
        return dict(
            record=nodes[ref],
            sources=origins,
            affected=consumers[offset : offset + 50],
            total=len(consumers),
            review=item.get("source_review"),
            issue=item.get("source_issue"),
            possible=matches[:50],
            findings=[n for n in nodes.values() if n["type"] == "finding" and not n["stale"]]
            if load_research_settings().knowledge_links_active
            else [],
            relations=RELATIONS,
            uses=USES,
        )


def cite(s, cmd: CiteFinding):
    from .decision_materials import materials

    _require(s)
    from .config import load_research_settings

    if not load_research_settings().knowledge_links_active:
        raise PermissionError("请先启用知识关联")
    if not cmd.confirm:
        raise ValueError("请先核对引用的原件和结论版本")
    request = cmd.model_dump()
    with s.transaction(write=True) as db:
        replay = prior(db, s.scope, cmd.operation_id, "finding_citation", request)
        if replay:
            return replay
        finding = s.one(db, "research_findings", "finding_id=?", cmd.finding_id)
        require_version(finding["current_revision"], cmd.expected_revision)
        source = (cmd.source_type, cmd.source_id, cmd.source_version)
        target = ("finding", cmd.finding_id, str(cmd.expected_revision))
        nodes, _, edges = _records(db, s, materials(db, s))
        if any(nodes.get(ref, {}).get("stale", True) for ref in [source, target]):
            raise Conflict("结论或引用的版本已变化")
        if target not in edges[source]:
            edge(db, s, source, target, "supports", "已核对承接", manual=True)
            record_change(
                db,
                s,
                subject_id=cmd.finding_id,
                subject_type="finding",
                event_id=cmd.operation_id,
                kind="citation_confirmed",
                refs=[cmd.source_id],
            )
        result = dict(finding_id=cmd.finding_id, version=cmd.expected_revision)
        receipt(db, s.scope, cmd.operation_id, "finding_citation", request, result)
        return result


def derived_stale(db, s, experiment_id):
    """Re-check ancestors when using a managed child as the next plan's experimental basis."""
    if not s.one(
        db, DEPENDENCIES, "consumer_type='experiment' AND consumer_id=?", experiment_id, required=False
    ):
        return False
    from .decision_materials import materials

    nodes, _, _ = _records(db, s, materials(db, s))
    return any(ref[:2] == ("experiment", experiment_id) and node["stale"] for ref, node in nodes.items())


def finding_impacts(db, s):
    """Add a warning beside a finding without mutating a reviewed statement or its formal status."""
    from .decision_materials import materials

    if schema_version(db) < 29 or not s.one(db, DEPENDENCIES, "consumer_type='finding'", required=False):
        return []
    nodes, parents, _ = _records(db, s, materials(db, s))
    result = []
    for ref, info in nodes.items():
        if ref[0] != "finding" or not parents[ref]:
            continue
        result.append(
            dict(
                finding_id=info["key"],
                revision=int(info["version"]),
                stale=info["stale"],
                sources=[nodes[p] for p in parents[ref] if p in nodes],
            )
        )
    return result
