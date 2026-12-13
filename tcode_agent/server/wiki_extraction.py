"""Import a schema-neutral, reviewed paper extraction into the Paper Wiki.

The runtime accepts ``tcode.paper-extraction/v1`` only. Extraction tools that
use another layout must convert to this schema before upload; the conversion is
outside this module and never imported by the server.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import re
from pathlib import Path
from typing import Any

from ..evidence.store import EvidenceStore, build_evidence_record
from .paper_library_loader import paper_library_module

ORIGIN = "paper_extraction"
SCHEMA = "tcode.paper-extraction/v1"
MEASUREMENT_SCHEMA = "tcode.measurement/v1"
MAX_JSON_BYTES = 4 * 1024 * 1024
MAX_PDF_BYTES = 64 * 1024 * 1024
MAX_ENTITIES = 100
MAX_RECORDS = 800
MAX_MEASUREMENTS = 400
SAFE_ID = re.compile(r"^[A-Za-z0-9_.:@-]{1,120}$")
SAFE_KIND = re.compile(r"^[A-Za-z\u4e00-\u9fff][A-Za-z0-9_\u4e00-\u9fff-]{0,63}$")
KIND_LABELS = {
    "paper": "论文", "protein": "蛋白", "mutation": "突变", "variant": "突变", "gene": "基因", "reading": "读物",
    "substrate": "底物", "compound": "化合物", "concept": "概念", "method": "方法",
}
KIND_ALIASES = {"variant": "mutation", "enzyme": "protein"}


def _kind_label(kind: str) -> str:
    return KIND_LABELS.get(kind, kind or "条目")


def _text(value: Any) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


def _digest(*parts: Any) -> str:
    data = json.dumps(parts, ensure_ascii=False, sort_keys=True, allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def _mapping(value: Any, label: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{label} 必须是对象")
    return value


def _rows(value: Any, label: str, limit: int) -> list[dict]:
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise ValueError(f"{label} 必须是对象数组")
    if len(value) > limit:
        raise ValueError(f"{label} 超过 {limit} 条")
    return value


def _index(rows: list[dict], key: str, label: str) -> dict[str, dict]:
    result: dict[str, dict] = {}
    for row in rows:
        identifier = _text(row.get(key))
        if not identifier or not SAFE_ID.fullmatch(identifier):
            raise ValueError(f"{label} 的 {key} 缺失或不合法")
        if identifier in result:
            raise ValueError(f"{label} 的 {key} 重复：{identifier}")
        result[identifier] = row
    return result


def _fields(row: dict, *omit: str) -> dict:
    nested = row.get("fields")
    result = dict(nested) if isinstance(nested, dict) else {}
    for key, value in row.items():
        if key in {"fields", "evidence", "id", "kind", "entity", "parent", "assay", "construct", "metrics",
                   "statement", "title", "section", *omit}:
            continue
        if (
            type(value) in (bool, int, str) and value != ""
            or type(value) is float and math.isfinite(value)
        ):
            result[key] = value
    return result


def _locations(row: dict, page_count: int, label: str) -> list[dict]:
    locations: list[dict] = []
    for entry in _rows(row.get("evidence"), f"{label}.evidence", 40):
        page = entry.get("page")
        locator = _text(entry.get("locator"))
        if type(page) is not int or not 1 <= page <= page_count or not locator:
            continue
        locations.append({
            "page": page,
            "locator": locator,
            "quote": _text(entry.get("quote")),
        })
    return locations


def _metrics(row: dict, label: str) -> list[dict]:
    values = []
    for entry in _rows(row.get("metrics"), f"{label}.metrics", 40):
        name = _text(entry.get("name"))
        value = entry.get("value")
        if not name or type(value) not in (int, float) or not math.isfinite(value):
            continue
        values.append({
            "metric": name[:120],
            "value": value,
            "unit": _text(entry.get("unit"))[:60],
        })
    return values


def _canonical_key(value: Any, kind: str, name: str, doc_id: str, *, identifier: str = "") -> str:
    explicit = _text(value)
    if explicit:
        if not re.fullmatch(r"[a-z][a-z0-9:_-]{2,160}", explicit):
            raise ValueError("canonical_key 只能包含小写字母、数字、冒号、下划线和连字符")
        return explicit
    from .paper_wiki_loader import paper_wiki_module

    return paper_wiki_module().identity.entity_key(kind, name, doc_id=doc_id, identifier=identifier)


def _statement(row: dict, fallback: str) -> str:
    return _text(row.get("statement")) or fallback


def extraction_evidence_id(doc_id: str, location: dict) -> str:
    return "extract-" + _digest(doc_id, {
        key: location[key] for key in ("page", "locator", "quote")
    })[:40]


def extraction_evidence_record(doc_id, location, record, *, workdir, digest):
    page, locator, quote = (location[key] for key in ("page", "locator", "quote"))
    metadata = record.get("metadata") or {}
    page_image = next(
        (item["image_path"] for item in (record.get("visual_artifacts") or {}).get("page_images", [])
         if item.get("page") == page and item.get("image_path")), None,
    )
    return build_evidence_record(
        evidence_id=extraction_evidence_id(doc_id, location), kind="paper_extraction_source",
        title=f"{metadata.get('title') or doc_id} · {locator}",
        content=quote or "未提供摘录。请在原文中核对这一位置。",
        source_type="paper", source_id=doc_id, source_path=record["pdf_path"],
        locator=f"PDF 第 {page} 页 · {locator}", citations=[{"doc_id": doc_id, "page": page}],
        artifact_refs={"doc_id": doc_id, **({"page_image_path": page_image} if page_image else {})},
        metadata={"extraction_source": True, "source_sha256": digest},
        tags=["paper", "paper_extraction_source"], workdir=workdir, defer_embedding=True,
    )


def prepare_extraction(wiki, pdf_path: Path, payload: dict, *, actor: str) -> dict:
    if not isinstance(payload, dict) or payload.get("schema") != SCHEMA:
        raise ValueError(f"请使用 {SCHEMA} 格式的抽取 JSON")

    source = _mapping(payload.get("source"), "source")
    title = _text(source.get("title"))
    expected_hash = _text(source.get("sha256")).casefold()
    with pdf_path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if not title:
        raise ValueError("抽取结果缺少 source.title")
    if expected_hash and digest != expected_hash:
        raise ValueError("JSON 的 source.sha256 与所选 PDF 不一致")

    paper = _mapping(payload.get("paper"), "paper")
    entities = _rows(payload.get("entities"), "entities", MAX_ENTITIES)
    records = _rows(payload.get("records"), "records", MAX_RECORDS)
    if not entities:
        raise ValueError("抽取结果至少需要一条 entity")

    entity_by_id = _index([{"id": item.get("id"), **item} for item in entities], "id", "entities")
    enabled_kinds = {
        str(item.get("type_id") or "") for item in wiki.list_entity_types().get("types", [])
    }
    for row in entity_by_id.values():
        kind = _text(row.get("kind"))
        kind = KIND_ALIASES.get(kind, kind)
        if not SAFE_KIND.fullmatch(kind):
            raise ValueError(f"实体 {row['id']} 的 kind 不合法")
        if kind not in enabled_kinds:
            raise ValueError(
                f"实体 {row['id']} 的类型 {kind} 未启用；请在实体类型管理中启用该类型，"
                "或改用工作区已启用的类型"
            )
        row["kind"] = kind
        if row.get("parent") and _text(row["parent"]) not in entity_by_id:
            raise ValueError(f"实体 {row['id']} 的 parent 不存在")
    parent_order = {key: index for index, key in enumerate(entity_by_id)}
    for row in entity_by_id.values():
        parent = _text(row.get("parent"))
        if parent and parent_order[parent] >= parent_order[row["id"]]:
            raise ValueError("entities 必须先声明 parent，再声明子实体")

    record_by_id = _index([{"id": item.get("id"), **item} for item in records], "id", "records")
    for row in record_by_id.values():
        kind = _text(row.get("kind"))
        if not SAFE_KIND.fullmatch(kind):
            raise ValueError(f"记录 {row['id']} 的 kind 不合法")
        for field in ("entity", "assay", "construct"):
            target = _text(row.get(field))
            if target and target not in entity_by_id and target not in record_by_id:
                raise ValueError(f"记录 {row['id']} 的 {field} 不存在")

    measurements = [
        row for row in records
        if _text(row.get("kind")) == "measurement"
    ]
    if len(measurements) > MAX_MEASUREMENTS:
        raise ValueError(f"测量超过 {MAX_MEASUREMENTS} 条")

    library_class = paper_library_module().PaperLibraryStore
    library = library_class(library_root=wiki.library_root, workdir=str(wiki.workdir))
    try:
        record = library.ingest_pdf(
            str(pdf_path), title=title, doi=_text(source.get("doi")), pmid=_text(source.get("pmid")),
        )["record"]
    except Exception as exc:
        if exc.__class__.__module__.startswith("pypdf"):
            raise ValueError("无法读取所选 PDF") from exc
        raise
    doc_id = record["doc_id"]
    page_count = int(record["metadata"]["page_count"])

    evidence: dict[str, dict] = {}
    warnings = ["抽取记录默认不勾选；请逐条核对数值、条件和原文位置后再批准。"]

    def add_evidence(row: dict, label: str, extra: dict | None = None) -> list[str]:
        locations = _locations(row, page_count, label)
        if extra:
            for location in _locations(extra, page_count, label):
                if location not in locations:
                    locations.append(location)
        if not locations:
            warnings.append(f"{label} 缺少有效的 PDF 页码或位置，未生成可发布结论。")
            return []
        ids = []
        for location in locations:
            eid = extraction_evidence_id(doc_id, location)
            ids.append(eid)
            if eid in evidence:
                continue
            evidence[eid] = extraction_evidence_record(doc_id, location, record, workdir=str(wiki.workdir), digest=digest)
        return list(dict.fromkeys(ids))

    def add_claim(owner: dict, claim_id: str, statement: str, row: dict, scope: dict, *,
                  extra_evidence: dict | None = None) -> bool:
        ids = add_evidence(row, claim_id, extra_evidence)
        if not ids:
            return False
        identity = [doc_id, claim_id] if scope.get("schema") == MEASUREMENT_SCHEMA else [
            doc_id, owner["canonical_key"], claim_id,
        ]
        owner["claims"].append({
            "claim_id": "extract-" + _digest(*identity)[:40],
            "statement": statement,
            "scope": {**scope, "source_doc_id": doc_id, "source_sha256": digest, "provenance": [
                {key: location[key] for key in ("page", "locator", "quote")}
                for location in _locations(row, page_count, claim_id) + (
                    _locations(extra_evidence or {}, page_count, claim_id)
                )
            ]},
            "evidence_ids": ids,
            "origin": ORIGIN,
            "support_status": "partially_supported",
            "evidence_links": [{
                "evidence_id": eid, "relation": "context_only",
                "note": "按 PDF 页码和位置定位；摘录及数值需对原文核对。",
            } for eid in ids],
        })
        return True

    def page(kind: str, key: str, name: str, summary: str, content: str, aliases: list[str]) -> dict:
        return {
            "page_type": kind, "canonical_key": key, "title": name,
            "aliases": [item for item in aliases if item],
            "summary": summary, "content": content,
            "origin": ORIGIN, "source_doc_ids": [doc_id], "claims": [],
        }

    authors = source.get("authors")
    if isinstance(authors, str):
        authors = [authors]
    authors = [item for item in (authors or []) if isinstance(item, str)]
    publication = " · ".join(filter(None, [
        "、".join(authors[:8]), str(source.get("year") or ""), _text(source.get("doi")),
    ]))
    paper_page = page(
        "paper", f"paper:{doc_id}", title, _text(paper.get("summary")) or f"{title} 的论文条目。",
        f"## 论文信息\n\n{publication or title}。", [title],
    )
    paper_sections = [dict(item) for item in _rows(paper.get("sections"), "paper.sections", 20)]
    metadata_fields = {
        key: source.get(key) for key in ("doi", "pmid", "journal", "year")
        if source.get(key) not in (None, "")
    }
    metadata_fields.update({"authors": authors, "title": title})
    paper_sections.insert(0, {
        "title": "文献信息", "statement": title, "fields": metadata_fields,
        "evidence": [{"page": 1, "locator": "Title"}],
    })
    for index, section in enumerate(paper_sections):
        title_text = _text(section.get("title")) or "论文资料"
        add_claim(
            paper_page, f"paper:{index}", _statement(section, title_text), section,
            {"entity_section": title_text, "profile_fields": _fields(section)},
        )

    pages: dict[str, dict] = {}
    root_pages: dict[str, dict] = {}
    root_keys: dict[str, str] = {}
    for entity_id, row in entity_by_id.items():
        kind = _text(row["kind"])
        name = _text(row.get("name"))
        if not name:
            raise ValueError(f"实体 {entity_id} 缺少 name")
        parent_id = _text(row.get("parent"))
        parent_page = pages.get(parent_id)
        mutation = kind in {"mutation", "variant"}
        standalone = row.get("standalone")
        if standalone is None:
            standalone = not mutation or (name.casefold() != "wt" and bool(_text(row.get("reference"))))
        if mutation and parent_page and not standalone:
            pages[entity_id] = parent_page
            continue
        identifier = ""
        identifiers = _mapping(row.get("identifiers"), f"entities[{entity_id}].identifiers")
        for namespace, value in identifiers.items():
            candidate = f"{_text(namespace).casefold()}:{_text(value)}"
            if re.fullmatch(r"(?:chebi|pubchem|uniprot|genbank|pdb):[a-z0-9._-]{1,32}", candidate):
                identifier = candidate
                break
        if mutation and parent_page:
            reference = _text(row.get("reference"))
            identity_name = f"{parent_page['canonical_key']} {name} {reference}"
            legacy_name = f"{entity_by_id.get(parent_id, {}).get('name', '')} {name} {reference}"
            identifier = ""
            title = f"{parent_page['title']} {name}"
        else:
            identity_name = legacy_name = name
            title = name
        key = _canonical_key(row.get("canonical_key"), kind, identity_name, doc_id, identifier=identifier)
        if not _text(row.get("canonical_key")):
            legacy = f"{kind}:entity:{_digest(kind, doc_id, legacy_name.casefold())[:32]}"
            legacy_keys = [legacy]
            # Generic compilation can only identify a paper-local mutation name.
            # Reuse it only when the incoming paper has one matching mutation.
            if mutation and parent_page and sum(
                _text(other.get("kind")).casefold() in {"mutation", "variant"}
                and _text(other.get("name")).casefold() == name.casefold()
                for other in entities
            ) == 1:
                legacy_keys.append(_canonical_key("", kind, name, doc_id))
            key = wiki.document_entity_key(kind, identity_name, doc_id, identifier=identifier, legacy_keys=legacy_keys)
        summary = _text(row.get("summary")) or (
            f"{title} 是 {parent_page['title']} 的变体。" if mutation and parent_page else f"{title} 的实体条目。"
        )
        content_parts = []
        if parent_page:
            content_parts.append(f"## 相关条目\n\n对应{_kind_label(parent_page['page_type'])}：{parent_page['title']}。")
        content_parts.append(f"## 来源\n\n首篇收录文献：{publication or title}。")
        owner = page(kind, key, title, summary, "\n\n".join(content_parts), row.get("aliases") or [])
        pages[entity_id] = owner
        root_pages[entity_id] = owner
        root = owner
        ancestor = parent_id
        while ancestor:
            root = pages.get(ancestor, root)
            ancestor = _text(entity_by_id.get(ancestor, {}).get("parent"))
        root_keys[entity_id] = root["canonical_key"]
        sections = _rows(row.get("sections"), f"entities[{entity_id}].sections", 30)
        for index, section in enumerate(sections):
            section_title = _text(section.get("title")) or "实体资料"
            add_claim(
                owner, f"{entity_id}:{index}", _statement(section, section_title), section,
                {"entity_section": section_title, "profile_fields": _fields(section)},
            )

    for entity_id, owner in root_pages.items():
        parent_id = _text(entity_by_id[entity_id].get("parent"))
        if parent_id and parent_id in root_pages:
            root_pages[parent_id]["content"] += f"\n\n相关条目：{owner['title']}。"

    assay_rows: dict[str, dict] = {}
    construct_rows: dict[str, dict] = {}
    for record_id, row in record_by_id.items():
        kind = _text(row["kind"])
        if kind == "measurement":
            continue
        owner = root_pages.get(_text(row.get("entity"))) or pages.get(_text(row.get("entity")))
        if owner is None:
            warnings.append(f"记录 {record_id} 缺少已声明的 entity，暂缓导入。")
            continue
        if kind == "construct":
            construct_rows[record_id] = row
        elif kind == "assay":
            assay_rows[record_id] = row
            continue
        section = _text(row.get("section")) or {
            "construct": "构建与表达", "assay": "实验测定", "inhibition": "抑制、稳定性与工艺",
            "mechanism": "结构、机制与不确定性", "observation": "观察记录", "quality": "数据质量",
        }.get(kind, kind)
        statement = _statement(row, f"{record_id}：{section}")
        add_claim(owner, f"{kind}:{record_id}", statement, row, {
            "entity_section": section, "profile_fields": _fields(row),
        })

    for record_id, row in record_by_id.items():
        if _text(row.get("kind")) != "measurement":
            continue
        assay = assay_rows.get(_text(row.get("assay")), {})
        construct = construct_rows.get(_text(row.get("construct")) or _text(assay.get("construct")), {})
        owner = (
            root_pages.get(_text(row.get("entity")))
            or pages.get(_text(row.get("entity")))
            or root_pages.get(_text(assay.get("entity")))
            or pages.get(_text(assay.get("entity")))
        )
        if owner is None:
            warnings.append(f"测量 {record_id} 缺少可确认的 entity，暂缓导入。")
            continue
        values = _metrics(row, record_id)
        assay_fields = _fields(assay)
        measurement_fields = _fields(row)
        conditions = " · ".join(filter(None, [
            _text(assay_fields.get("reaction")), _text(assay_fields.get("direction")),
            _text(measurement_fields.get("participant")),
            f"pH {assay_fields['ph']}" if assay_fields.get("ph") is not None else "",
            f"{assay_fields['temperature']} °C" if assay_fields.get("temperature") is not None else "",
        ]))
        rendered = "；".join(
            f"{item['metric']} {item['value']} {item['unit']}".rstrip() for item in values
        )
        statement = " · ".join(filter(None, [record_id, conditions]))
        statement = f"{statement}：{rendered}" if rendered else statement
        added = add_claim(owner, f"measurement:{record_id}", statement, row, {
            "schema": MEASUREMENT_SCHEMA,
            "metrics": values,
            "measurement": {"id": record_id, **measurement_fields},
            "assay": {"id": _text(assay.get("id")), **assay_fields},
            "construct": {"id": _text(construct.get("id")), **_fields(construct)},
            "protein_key": root_keys.get(_text(row.get("entity"))) or root_keys.get(_text(assay.get("entity"))),
            "entity": {"canonical_key": owner["canonical_key"], "title": owner["title"], "kind": owner["page_type"]},
        }, extra_evidence=assay or construct)
        if not added:
            continue

    operations = {item["canonical_key"]: item for item in [paper_page, *root_pages.values()]}
    if len({id(item) for item in [paper_page, *root_pages.values()]}) != len(operations):
        raise ValueError("多个抽取对象指向同一 Wiki 身份，请先核对 canonical_key")
    EvidenceStore.upsert_many(list(evidence.values()), workdir=str(wiki.workdir))
    import_key = _digest("paper-extraction/v1", {
        key: value for key, value in payload.items() if key not in {"run", "review"}
    }, digest)
    return {
        "operations": [{"type": "upsert_page", "page": item} for item in operations.values()],
        "trigger_kind": ORIGIN,
        "trigger_doc_ids": [doc_id],
        "created_by": actor,
        "compiler_version": "paper-extraction/v1",
        "idempotency_key": import_key,
        "warnings": warnings,
    }


def stage_extraction(wiki, prepared: dict) -> dict:
    proposal = wiki.stage_proposal(**prepared)
    review = wiki.get_proposal(proposal["proposal_id"])["review_model"]
    measurements = sum(
        (change.get("after") or {}).get("scope", {}).get("schema") == MEASUREMENT_SCHEMA
        for item in review["operations"] for change in item["claim_changes"]
    )
    return {
        "proposal_id": proposal["proposal_id"],
        "status": proposal["status"],
        "doc_id": prepared["trigger_doc_ids"][0],
        "pages": len(review["operations"]),
        "measurements": measurements,
        "warnings": prepared["warnings"],
    }


def export_measurements(claims: list[dict]) -> io.BytesIO:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font
    from openpyxl.utils import get_column_letter

    columns = [
        ("source_doc_id", "来源文档"),
        ("measurement_id", "测量 ID"),
        ("entity", "实体"),
        ("metric", "指标"),
        ("value", "数值"),
        ("unit", "单位"),
        ("conditions", "条件"),
        ("measurement_fields", "测量字段"),
        ("assay_fields", "测定字段"),
        ("construct_fields", "构建字段"),
        ("locator", "原文位置"),
        ("quote", "原文摘录"),
    ]
    with io.BytesIO() as output:
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "measurements"
        sheet.append([f"{label}\n{key}" for key, label in columns])
        sheet.row_dimensions[1].height = 30
        for cell in sheet[1]:
            cell.alignment = Alignment(wrap_text=True, vertical="center")
            cell.font = Font(bold=True)
            sheet.column_dimensions[get_column_letter(cell.column)].width = 18
        for claim in claims:
            scope = claim.get("scope") or {}
            values = scope.get("metrics") or []
            sources = scope.get("provenance") or []
            base = {
                "source_doc_id": scope.get("source_doc_id", ""),
                "measurement_id": (scope.get("measurement") or {}).get("id", claim.get("claim_id", "")),
                "entity": (scope.get("entity") or {}).get("title", ""),
                "conditions": "；".join(
                    f"{key}={value}" for key, value in (scope.get("assay") or {}).items()
                    if key not in {"evidence"} and value not in (None, "")
                ),
                "measurement_fields": json.dumps(scope.get("measurement") or {}, ensure_ascii=False),
                "assay_fields": json.dumps(scope.get("assay") or {}, ensure_ascii=False),
                "construct_fields": json.dumps(scope.get("construct") or {}, ensure_ascii=False),
                "locator": "；".join(f"PDF 第 {item.get('page')} 页 · {item.get('locator', '')}" for item in sources)
                           or (f"PDF 第 {scope['page']} 页" if scope.get("page") else ""),
                "quote": "\n".join(str(item.get("quote") or "") for item in sources if item.get("quote")),
            }
            if values:
                for value in values:
                    sheet.append([base["source_doc_id"], base["measurement_id"], base["entity"],
                                  value.get("metric", ""), value.get("value"), value.get("unit", ""),
                                  base["conditions"], base["measurement_fields"], base["assay_fields"],
                                  base["construct_fields"], base["locator"], base["quote"]])
            else:
                sheet.append([base["source_doc_id"], base["measurement_id"], base["entity"],
                              scope.get("fact_label", ""), claim.get("statement", ""), "", base["conditions"], base["measurement_fields"],
                              base["assay_fields"], base["construct_fields"], base["locator"], base["quote"]])
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
        workbook.save(output)
        return io.BytesIO(output.getvalue())
