"""Validate the returned statistics against the two original tables, then update one question.

These registered readings live under the original history permission. They must
not turn into unrestricted project observations or be counted as fresh samples.
"""

from __future__ import annotations

import json
from dataclasses import replace

from ..server import research_counter as counter
from . import decision_materials, followups, history_science, question_inputs
from .decision_models import Material
from .decision_schema import SCOPE_WHERE
from .decision_store import Conflict, digest, insert, uid
from .models import canonical_json, utc_now_iso

KIND = "question_readings"


def validate(work, result):
    if "analysis" in work.spec:
        from .analysis_receipts import validate as check_analysis

        return check_analysis(work, result)
    if not isinstance(result, dict) or result.get("complete") is not True:
        raise ValueError("只有预览或不完整回执")
    if len(canonical_json(result).encode()) > counter.LIMITS["output_bytes"]:
        raise ValueError("输出超出批准上限")
    artifact = result.get("artifact")
    if not isinstance(artifact, dict) or result.get("sha256") != digest(artifact):
        raise ValueError("产物摘要不符")
    expected = {
        "contract": counter.CONTRACT,
        "request_key": work.key,
        "approved": work.binding,
        "owner": digest(work.s.scope),
        "inputs": work.spec["input_digest"],
        "target_version": work.spec["target"]["version"],
    }
    if any(artifact.get(k) != v for k, v in expected.items()) or set(artifact) != set(
        expected
    ) | {"label_version", "metrics"}:
        raise Conflict("回执主体、输入或版本不符")
    charge = result.get("charge")
    if (
        not isinstance(charge, dict)
        or charge.get("pricing") != "local_free"
        or charge.get("currency") != counter.LIMITS["currency"]
        or type(charge.get("cost_micros")) is not int
        or charge["cost_micros"] != 0
        or type(charge.get("tool_calls")) is not int
        or charge["tool_calls"] != 1
        or type(charge.get("elapsed_ms")) is not int
        or not 0 <= charge["elapsed_ms"] <= counter.LIMITS["wall_seconds"] * 1000
    ):
        raise Conflict("未收到可信的本机免费使用回执")
    batches, version = question_inputs.load_rows(work.s, work.spec["inputs"])
    if artifact["label_version"] != version or charge.get("rows") != sum(
        map(len, batches)
    ):
        raise Conflict("标签或行数不一致")
    # Independent calculation, by partition rather than the target's counters.
    expected_metrics = []
    for n, rows in enumerate(batches):
        categories = sorted({row[0] for row in rows})
        if len(categories) != 2:
            raise ValueError("分组不完整")
        for key in categories:
            pairs = [(a, b) for k, a, b in rows if k == key]
            wrong = sum(1 for a, b in pairs if a != b)
            expected_metrics.append(
                {
                    "batch": n,
                    "group": key,
                    "total": len(pairs),
                    "correct": len(pairs) - wrong,
                }
            )
    if canonical_json(artifact["metrics"]) != canonical_json(expected_metrics):
        raise Conflict("本地逐行复算与回传不一致")
    return expected_metrics, version


def _sources(originals, metrics, receipt):
    sources = []
    for i, src in enumerate(originals[:2]):
        k, n, groups, _ = history_science._counts(src)
        observed = {v["group"]: v for v in metrics if v["batch"] == i}
        if {key: v["total"] for key, v in observed.items()} != groups or sum(
            v["correct"] for v in observed.values()
        ) != k:
            raise Conflict("作业分组或总数与事前材料不一致")
        text = (
            f"评测总体正确数 {k}/{n}，"
            + "，".join(
                f"来源{key} {v['correct']}/{v['total']}" for key, v in observed.items()
            )
            + "。"
        )
        sources.append(replace(src, text=text, version=digest([receipt, i]), record={}))
    return sources


def record(db, work, metrics, label_version, version, job_id, now):
    """Use the material validator once per metric, in the same transaction as its receipt."""
    s, spec = work.s, work.spec
    qid = spec["question_id"]
    row = followups.get(db, s, qid)
    analysis = "analysis" in spec
    if not analysis:
        _, _, originals = followups._original(db, s, row["finding_id"], now)
        _sources(originals, metrics, version)
    entries = {}
    for metric in ([] if analysis else metrics):
        for name in ("correct", "total"):
            key = digest([job_id, version, metric["batch"], metric["group"], name])
            cmd = Material(
                question_id=qid,
                operation_id=key,
                expected_revision=spec["question_revision"],
                kind="paired_count",
                source=job_id,
                source_version=version,
                field=name,
                count=metric[name],
                sample_id=digest(
                    [spec["inputs"][metric["batch"]]["sha256"], metric["group"]]
                ),
                label_version=label_version,
            )
            entries[key] = decision_materials._assemble(cmd, {}, {})
    note = {
        "history": True,
        "generation": row["generation"],
        "qid": qid,
        "job_id": job_id,
        "follow_revision": row["revision"],
        "source_digest": spec["input_digest"],
        "prediction": spec["prediction"],
        "request_key": work.key,
        "artifact": version,
        "metrics": metrics,
        "readings": entries,
    }
    kind = "question_analysis" if analysis else KIND
    if analysis:
        note.update(method=spec["check"], labels=label_version, review=spec["review"],
                    program=spec["analysis"]["source_digest"], environment=spec["analysis"]["environment_digest"])
    subject = digest([work.key, version])
    existing = s.one(
        db,
        "research_review_notes",
        "kind=? AND subject=?",
        kind,
        subject,
        required=False,
    )
    if existing:
        if existing["body"] != canonical_json(note):
            raise Conflict("已登记过同一版本的不同结果")
        return existing["note_id"]
    key = uid("review")
    insert(
        db,
        "research_review_notes",
        s.scope,
        note_id=key,
        kind=kind,
        subject=subject,
        body=canonical_json(note),
        created_at=utc_now_iso(),
    )
    from .history_findings import _edges

    _edges(db, s, json.loads(row["baseline"])["refs"], ("review", key, version))
    if not analysis:
        followups.mark(db, s, qid=qid)
    else:
        from . import wake

        wake.stage(db, "question", s.scope)
    return key


def verified(db, s, row, note_id="", *, analysis=False):
    from .execution import OFFERS
    from .question_execution import JOBS

    item = db.execute(
        f"""SELECT note_id,body FROM research_review_notes WHERE {SCOPE_WHERE}
        AND kind=? AND json_extract(body,'$.qid')=? AND json_extract(body,'$.generation')=?
        AND json_extract(body,'$.follow_revision')=? ORDER BY sequence DESC LIMIT 1""",
        (*s.scope, "question_analysis" if analysis else KIND, row["question_id"], row["generation"], row["revision"]),
    ).fetchone()
    if not item and not note_id:
        return None
    if not item or note_id and item["note_id"] != note_id:
        raise Conflict("本次实测已被替代")
    note = json.loads(item["body"])
    link = s.one(
        db,
        JOBS,
        "request_key=? AND job_id=? AND state='settled'",
        note["request_key"],
        note["job_id"],
        required=False,
    )
    if not link:
        if not note_id:
            return
        raise Conflict("回执尚待对账")
    info = json.loads(link["receipt"])
    if (
        info.get("outcome") != "validated"
        or info.get("reading") != item["note_id"]
        or info.get("evidence") != digest(note)
        or info.get("artifact") != note["artifact"]
        or note["prediction"] != json.loads(row["baseline"])["prediction"]
    ):
        raise Conflict("实测来源或回执已变化")
    offer = s.one(
        db, OFFERS, "offer_id=? AND binding=?", link["offer_id"], link["binding"]
    )
    spec = json.loads(offer["specification"])
    if (
        digest(spec) != link["binding"]
        or ("analysis" in spec) != analysis
        or spec["question_id"] != row["question_id"]
        or spec["access"] != row["generation"]
        or spec["request_key"] != link["request_key"]
    ):
        raise Conflict("原申请与实测不符")
    question_inputs.verify_files(db, s, spec, settled=True)
    return item["note_id"], note


def project(db, s, row, originals, limit):
    from .follow_review import _counts

    pair = verified(db, s, row)
    if not pair:
        return
    key, note = pair
    sources = _sources(originals, note["metrics"], note["artifact"])
    result = _counts(row, originals, [(item, limit + 1) for item in sources], limit)
    if not result.get("observed"):
        return
    result.update(
        basis="已批准作业的分组复核",
        reading=key,
        job_id=note["job_id"],
        refs=[s.ref() for s in originals[:2]],
    )
    return result
