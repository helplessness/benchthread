"""Select only owner-bound, immutable outputs for the one supported question check.

A suggestion carries file hashes, never a user path, individual prediction, arbitrary
tool argument or free-form command. Discovery only uses previously recorded metadata.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import stat
from pathlib import Path

from fastapi import HTTPException

from ..server import managed_files
from . import history_science as science
from .decision_store import Conflict, digest
from .versions import version_root

MAX_BYTES = 2 * 1024 * 1024
MAX_ROWS = 20_000
FIELDS = ("sample_id", "group", "actual", "predicted", "label_version")
_NAMES = {
    "样本编号": "sample_id",
    "样本id": "sample_id",
    "sample": "sample_id",
    "id": "sample_id",
    "分组": "group",
    "来源": "group",
    "source": "group",
    "组别": "group",
    "真实标签": "actual",
    "truth": "actual",
    "label": "actual",
    "y_true": "actual",
    "预测标签": "predicted",
    "预测": "predicted",
    "prediction": "predicted",
    "y_pred": "predicted",
    "标签版本": "label_version",
    "schema_version": "label_version",
}
_TOKEN = re.compile(r"[\w.\-]{1,96}")
_SHA = re.compile(r"[a-f0-9]{64}")


def snapshot(s, item):
    """The only readable file is the archived digest under this exact project."""
    sha = item["sha256"]
    if not _SHA.fullmatch(sha) or not 0 < item["size"] <= MAX_BYTES:
        raise ValueError("逐条记录未冻结或超出本次复核的文件上限")
    folder = version_root(s.workdir, s.scope[:3], s.research_id)
    with managed_files.opened(folder.parent.parent, folder / sha) as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) != item["size"] or hashlib.sha256(data).hexdigest() != sha:
        raise Conflict("原文件版本已变化，请重新核对")
    return data


def header(data):
    if len(data) >= 1024 and b"\n" not in data[:1024]:
        raise ValueError("表头超出允许范围")
    first = data[:1024].split(b"\n", 1)[0].decode("utf-8-sig").strip()
    delim = "\t" if "\t" in first else ","
    names = [
        v.strip().casefold()
        for v in next(csv.reader([first], delimiter=delim, strict=True))
    ]
    fields = [_NAMES.get(n, n) for n in names]
    if sorted(fields) != sorted(FIELDS):
        raise ValueError("逐条预测缺少必要字段或含额外列")
    return {"delimiter": delim, "columns": fields}


def prediction_format(prefix):
    try:
        return header(prefix)
    except (ValueError, StopIteration, csv.Error):
        return False


def _pin(s, art):
    sha = art["sha256"]
    if not _SHA.fullmatch(sha):
        raise ValueError("归档版本无效")
    folder = version_root(s.workdir, s.scope[:3], s.research_id)
    with managed_files.parent(folder.parent.parent, folder / sha) as (directory, name):
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != art["size"]:
        raise ValueError("归档文件已被替换")
    return digest([info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns, info.st_mtime_ns,
                   art["relative_path"], art.get("prediction_format")])


def _format(art, path):
    fmt = art.get("prediction_format")
    if isinstance(fmt, dict) and fmt.get("delimiter") in (",", "\t"):
        cols = fmt.get("columns")
        if (isinstance(cols, list) and len(cols) == len(FIELDS)
                and all(c in FIELDS for c in cols) and sorted(cols) == sorted(FIELDS)):
            return {"delimiter": fmt["delimiter"], "columns": cols}
    # An old manifest may explicitly name a prediction output. Its header
    # is checked after consent and before admission. Never guess for arbitrary CSVs.
    if "prediction_format" not in art and (
        art.get("name") == "predictions" or path.stem.casefold() == "predictions"
    ):
        return {"pending_header": True}


def prediction_artifacts(artifacts):
    """Yield only frozen prediction tables with a recognized manifest or legacy name."""
    if not isinstance(artifacts, list) or len(artifacts) > 64:
        return
    eligible = [
        v
        for v in artifacts
        if isinstance(v, dict)
        and v.get("archived") is True
        and isinstance(v.get("sha256"), str)
        and _SHA.fullmatch(v["sha256"])
        and type(v.get("size")) is int
        and 0 < v["size"] <= MAX_BYTES
        and isinstance(v.get("relative_path"), str)
        and Path(v["relative_path"]).suffix.lower() in (".csv", ".tsv")
    ]
    if len(eligible) > 6:
        return
    for art in eligible:
        path = Path(art["relative_path"])
        if path.is_absolute() or any(part.startswith(".") for part in path.parts):
            continue
        fmt = _format(art, path)
        if not fmt:
            continue
        yield art, fmt


def _options(db, s, source):
    if source.locator.get("kind") != "experiment" or source.role != "report":
        return {}
    row = s.one(
        db,
        "research_experiments",
        "experiment_id=? AND frozen_at<>''",
        source.locator["id"],
        required=False,
        columns="output_artifacts_json,workflow_run_id,frozen_at",
    )
    if not row or not row["workflow_run_id"]:
        return {}
    artifacts = json.loads(row["output_artifacts_json"])
    out = {}
    for art, fmt in prediction_artifacts(artifacts):
        try:
            pinned = _pin(s, art)
        except (OSError, HTTPException, ValueError):
            continue
        item = dict(
            sha256=art["sha256"],
            size=art["size"],
            pinned=pinned,
            **fmt,
            experiment=source.ident,
            source_version=source.version,
            run=digest(row["workflow_run_id"]),
            input_id=source.ident,
            frozen=row["frozen_at"],
        )
        out.setdefault(item["sha256"], item)
    return out


def choose(db, s, sources, selection="", *, analysis=False):
    left, right = sources[:2]
    names = (science._counts(left), science._counts(right))
    if (
        not all(names)
        or left.root == right.root
        or science.incompatible(left, right)
        or any((t[3] and not analysis) or t[1] > MAX_ROWS or len(t[2]) != 2 for t in names)
        or names[0][2].keys() != names[1][2].keys()
    ):
        raise Conflict("两批材料无法逐组核对，或已有可复用的正确数")
    sets = [_options(db, s, src) for src in (left, right)]
    for by_hash, totals in zip(sets, names):
        for candidate in by_hash.values():
            candidate["rows"] = totals[1]
    candidates = [
        (x, y)
        for x in sets[0].values()
        for y in sets[1].values()
        if x["sha256"] != y["sha256"] and x["run"] != y["run"]
        and not (analysis and (x.get("pending_header") or y.get("pending_header")))
    ]
    if not candidates or len(candidates) > 4:
        raise Conflict("还没有可唯一定位的两份冻结预测表，先等已有结果。")
    slate = digest(sorted(digest(pair) for pair in candidates))
    choices = []
    for pair in candidates:
        key = digest([s.scope, slate, pair])
        if (len(candidates) == 1 and not selection) or key == selection:
            return list(pair), []
        choices.append(
            {
                "id": key,
                "label": " · ".join(
                    f"第{i}批 {p['size']} 字节（{p['sha256'][:6]}）"
                    for i, p in enumerate(pair, 1)
                ),
            }
        )
    if selection:
        raise Conflict("候选文件已变化，请重新核对")
    return [], choices


def verify_files(db, s, spec, *, settled=False):
    """A previous receipt grants neither access nor durability to a deleted input."""
    files = spec["inputs"]
    if len(files) != 2 or digest(files) != spec["input_digest"]:
        raise Conflict("本次输入清单已变化")
    for item in files:
        source = s.one(
            db,
            "research_history_sources",
            "source_id=? AND source_version=? AND status='active'",
            item["experiment"],
            item["source_version"],
            columns="locator",
        )
        locator = json.loads(source["locator"])
        if locator["kind"] != "experiment":
            raise Conflict("输入类型已变化")
        row = s.one(
            db,
            "research_experiments",
            "experiment_id=? AND frozen_at=?",
            locator["id"],
            item["frozen"],
            columns="output_artifacts_json,workflow_run_id",
        )
        manifest = next((
            record for record in json.loads(row["output_artifacts_json"])
            if isinstance(record, dict)
            and record.get("archived") is True
            and (record.get("sha256"), record.get("size"))
            == (item["sha256"], item["size"])
        ), None)
        if digest(row["workflow_run_id"]) != item["run"] or not manifest:
            raise Conflict("原归档已更正或移除")
        try:
            current = _pin(s, manifest)
            if item.get("pinned") and item["pinned"] != current:
                raise Conflict("归档文件版本已变化")
            if settled and not item.get("pinned"):
                # Only pre-upgrade *settled* receipts lack an inode binding.
                snapshot(s, item)
        except (OSError, ValueError, KeyError, HTTPException) as exc:
            raise Conflict("原始预测表已不可用") from exc


def approved_data(s, item):
    raw = snapshot(s, item)
    fmt = header(raw)
    if not item.get("pending_header") and fmt != {k: item[k] for k in ("delimiter", "columns")}:
        raise Conflict("输入字段已变化")
    return raw, fmt


def prediction_rows(raw, fmt, limit=MAX_ROWS):
    """Validate the existing five-column table without assuming how batches relate."""
    records = csv.reader(
        io.StringIO(raw.decode("utf-8-sig"), newline=""),
        delimiter=fmt["delimiter"],
        strict=True,
    )
    if next(records, None) is None:
        raise ValueError("缺少样本表头")
    for index, fields in enumerate(records):
        if (
            index >= min(MAX_ROWS, limit)
            or len(fields) != len(FIELDS)
            or any(
                not _TOKEN.fullmatch(value)
                or value in ("-", ".")
                or value.casefold()
                in {"na", "nan", "null", "none", "unknown", "缺失", "未知"}
                for value in fields
            )
        ):
            raise ValueError("样本行不完整或不在本次核对范围")
        yield dict(zip(fmt["columns"], fields))


def load_rows(s, files):
    """Validate structure and provenance separately from counting. No result exists before approval."""
    seen, versions = set(), set()
    groups = []
    if (
        len(files) != 2
        or files[0]["sha256"] == files[1]["sha256"]
        or files[0]["run"] == files[1]["run"]
    ):
        raise ValueError("来源未独立")
    for item in files:
        raw, fmt = approved_data(s, item)
        batch = []
        for row in prediction_rows(raw, fmt, item["rows"]):
            if row["sample_id"] in seen:
                raise ValueError("样本重叠，不能作为独立批次")
            seen.add(row["sample_id"])
            versions.add(row["label_version"])
            batch.append((row["group"], row["actual"], row["predicted"]))
        if not batch or len(batch) != item["rows"]:
            raise ValueError("批次行数和已确认范围不一致")
        groups.append(batch)
    if len(versions) != 1:
        raise ValueError("两批标签版本不同")
    return groups, digest(list(versions))
