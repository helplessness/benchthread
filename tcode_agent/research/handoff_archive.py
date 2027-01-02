"""Small, strictly data-only ResearchPack v2 view for selective research handoff."""

from __future__ import annotations

import base64
import binascii
import io
import re
import tempfile
import zipfile
from collections import defaultdict
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, FiniteFloat, model_validator

from .config import load_research_settings
from .decision_models import Contract
from .decision_store import Conflict, digest
from .models import canonical_json
from .pack import ResearchPackRedactor
from .pack_importer import ResearchPackArchiveInspector
from .pack_v2 import ResearchPackV2Builder
from .pack_v2_models import ResearchPackV2Scope

FORMAT = "benchthread.review/1"
MAX_BYTES = 2 * 1024 * 1024
INDEX = "research_review"
Ref = Annotated[str, Field(pattern=r"^ref-[0-9a-f]{32}$")]
Text = Annotated[str, Field(max_length=2001)]
_CONTACT = re.compile(
    r"(?i)(?:https?://|file:/{1,3}|s3://|ssh://|(?:/|[A-Za-z]:\\)(?:etc|var|usr|private|tmp|root|data|opt|users|home)[/\\])\S+"
    r"|(?:\b(?:ou|oc|on|cli)_[a-z0-9_-]{5,}\b|\b(?:sk|ghp|github_pat|xoxb|xoxp)[_-][a-z0-9_-]{6,}\b)"
    r"|(?:Bearer\s+|(?:secret|authorization|access[_ -]?token|api[_ -]?key|password|token|密钥|密码|令牌)\s*[=:：]\s*)\S+"
    r"|(?<!\d)(?:\+?86[ -]?)?1[3-9]\d{9}(?!\d)"
)
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\u202a-\u202e\u2066-\u2069]")


_SENSITIVE_FIELD = re.compile(
    r"""(?ix)
        (?:["']?)(?:api[_-]?key|access[_-]?token|refresh[_-]?token|private[_-]?key|
        app[_-]?secret|secret|authorization|token|password|passwd|cookie|set-cookie|
        client[_-]?secret|credential|receive[_-]?id|webhook|密码|口令|密钥|令牌)(?:["']?)\s*[:=：]\s*
        (?:"[^"]*"|'[^']*'|[^\r\n]+)
    """
)
_PRIVATE_BLOCK = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)", re.I | re.S
)


def clean(text, redactor):
    if text is None:
        return ""
    value = _CONTROL.sub("", _PRIVATE_BLOCK.sub("[已隐藏]", str(text)))
    value = _SENSITIVE_FIELD.sub("[已隐藏]", value)
    return redactor.text(_CONTACT.sub("[已隐藏]", value))[:2000].strip()


class Entry(Contract):
    ref: Ref
    category: Literal[
        "question",
        "experiment",
        "hypothesis",
        "plan",
        "protocol",
        "decision",
        "material",
        "statistics",
        "failure",
    ]
    version: str = Field(min_length=1, max_length=200)
    title: Text
    detail: Text = ""
    when: Text = ""
    limit: Text = ""
    review: Text = ""
    next_step: Text = ""
    locator: Text = ""
    original: Literal["reference", "readings", "summary"] = "summary"
    readings: list[FiniteFloat] = Field(default_factory=list, max_length=2000)
    refs: list[Ref] = Field(default_factory=list, max_length=2000)
    supersedes: Ref | None = None
    stale: bool = Field(default=False, strict=True)


class Selection(Contract):
    format: Literal["benchthread.review/1"] = FORMAT
    source: Ref
    title: Text
    items: list[Entry] = Field(min_length=1, max_length=4000)
    originals: bool = Field(strict=True)
    redactions: int = Field(ge=0, strict=True)

    @model_validator(mode="after")
    def validate_references(self):
        ids = {item.ref for item in self.items}
        if len(ids) != len(self.items) or self.source in ids:
            raise ValueError("交接引用重复")
        fields = ("title", "detail", "when", "limit", "review", "next_step", "locator", "version")
        redactor = ResearchPackRedactor(max_string_chars=2000)
        if clean(self.title, redactor) != self.title:
            raise ValueError("请核对交接名称")
        versions = {item.ref: item for item in self.items}
        checked = set()
        for item in self.items:
            refs = set(item.refs) | ({item.supersedes} if item.supersedes else set())
            if item.ref in refs or not refs <= ids:
                raise ValueError("交接材料中存在断开的引用")
            if len(set(item.refs)) != len(item.refs):
                raise ValueError("同一条材料引用重复")
            chain, current = set(), item
            while current.supersedes and current.ref not in checked:
                older = versions.get(current.supersedes)
                if older is None or current.ref in chain or older.category != item.category:
                    raise ValueError("版本链无效，请检查被替代的记录")
                chain.add(current.ref)
                current = older
            checked.update(chain)
            if bool(item.readings) != (item.original == "readings") or (
                item.readings and (not self.originals or item.category != "material")
            ):
                raise ValueError("读数与交接范围不符")
            if any(clean(getattr(item, field), redactor) != getattr(item, field) for field in fields):
                raise ValueError("交接文件含疑似私密字段，请重新预览")
        if len(canonical_json(self.model_dump()).encode()) > MAX_BYTES - 100_000:
            raise ValueError("范围过大，请减少选择的课题内容或不包含原始读数")
        return self


def mark_dependent_entries(entries):
    """Unresolved sources affect dependents. A corrected version can stand on its own."""
    children = defaultdict(set)
    for entry in entries.values():
        for parent in entry.refs:
            children[parent].add(entry.ref)
    pending = [key for key, entry in entries.items() if entry.stale]
    while pending:
        for key in children[pending.pop()]:
            if not entries[key].stale:
                entries[key].stale = True
                pending.append(key)


def settings(*, importing=False):
    config = load_research_settings()
    if not config.research_pack_active or (importing and not config.research_pack_import_active):
        raise PermissionError("工作区未开放研究包导入" if importing else "工作区未开放研究包")
    return config


class _ReviewBuilder(ResearchPackV2Builder):
    """Use the standard v2 checksums, compatibility reports, safety notices and file layout."""

    def _overview(self, pack_id, collected, scope):
        overview = super()._overview(pack_id, collected, scope)
        overview.update(
            summary="选定问题的只读研究记录。请使用支持研究交接的版本阅读。", **{INDEX: collected[INDEX]}
        )
        return overview


def create(s, selection):
    config = settings()
    builder = _ReviewBuilder(**s.owner, settings=config)
    scope = ResearchPackV2Scope(mode="project", research_ids=[selection.source])
    data = selection.model_dump()
    fingerprint = digest(data)
    pack_id = "pack-review-" + fingerprint.split(":")[-1][:32]
    empty = (
        "findings",
        "experiences",
        "conflicts",
        "resolutions",
        "episodes",
        "knowledge_links",
        "evidence",
        "wiki_pages",
        "activities",
        "checkpoints",
        "artifacts",
        "papers",
        "events",
    )
    collected = {k: [] for k in empty}
    collected.update(
        {
            INDEX: data,
            "source_digest": fingerprint,
            "source_research_ids": [selection.source],
            "projects": [dict(research_id=selection.source, title=selection.title, status="archived")],
            "counts": dict.fromkeys(empty, 0) | {"research_review": len(selection.items), "projects": 1},
            "dependency_counts": {},
            "durability_counts": {},
            "routing_counts": {},
            "privacy_report": dict(
                profile="strict", redactions=selection.redactions, originals=selection.originals
            ),
            "compatibility_report": dict(
                automatic_execution_allowed=False,
                requires_review_reader=FORMAT,
                unavailable_without_reader=["research_review"],
            ),
        }
    )
    content = io.BytesIO()
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder) / pack_id
        root.mkdir()
        builder._materialize_v2(
            root, pack_id, collected, scope=scope, lineage={}, attribution_mode="anonymous", display_name=""
        )
        with zipfile.ZipFile(content, "w", compression=zipfile.ZIP_STORED) as archive:
            for path in sorted(root.rglob("*")):
                if path.is_file():
                    archive.write(path, pack_id + "/" + path.relative_to(root).as_posix())
        if content.tell() > MAX_BYTES:
            raise ValueError("交接内容超过 2 MiB，请减少选择范围")
        file = Path(folder) / "selection.researchpack.zip"
        file.write_bytes(content.getvalue())
        if _inspect(file, config).model_dump() != data:
            raise Conflict("交接内容与预览不一致")
    return content.getvalue()


def _inspect(file, config):
    with zipfile.ZipFile(file, "r") as handle:
        members = handle.infolist()
        if len(members) > 64 or sum(m.file_size for m in members) > MAX_BYTES:
            raise ValueError("交接仅支持 2 MiB 内的精选研究包")
    inspected = ResearchPackArchiveInspector(settings=config).inspect(file)
    overview = inspected.data["handoff_overview"]
    if (
        INDEX not in overview
        or not isinstance(overview[INDEX], dict)
        or overview[INDEX].get("format") != FORMAT
    ):
        raise ValueError("缺少可识别的问题和判断版本，请在原工作区使用研究交接导出")
    result = Selection.model_validate(overview[INDEX])
    if (
        inspected.manifest.get("source_digest") != digest(result.model_dump())
        or inspected.manifest["scope"].get("source_research_ids") != [result.source]
        or overview.get("automatic_execution_allowed") is not False
    ):
        raise ValueError("交接范围与研究包不一致")
    return result


def unpack(encoded):
    config = settings(importing=True)
    try:
        raw = base64.b64decode(encoded, validate=True)
        if len(raw) > MAX_BYTES:
            raise ValueError("请选择 2 MiB 内的交接文件")
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / "selection.researchpack.zip"
            file.write_bytes(raw)
            return _inspect(file, config)
    except (
        zipfile.BadZipFile,
        binascii.Error,
        EOFError,
        UnicodeError,
        RecursionError,
        KeyError,
        TypeError,
        RuntimeError,
        AttributeError,
    ) as exc:
        raise ValueError("无法读取研究包，请重新导出后再试") from exc
