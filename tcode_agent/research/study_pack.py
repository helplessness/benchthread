"""Minimal report export through the existing ResearchPack v2 store, validator and importer."""

from __future__ import annotations

import threading
import time

from pydantic import Field

from . import study_report, study_transfer
from .decision_models import Key, Write
from .decision_store import (
    Conflict,
    DecisionStore,
    insert,
    prior,
    receipt,
    require_version,
)
from .pack import _sha256_file
from .pack_store import ResearchPackStore
from .pack_v2 import ResearchPackV2Builder, ResearchPackV2Scope

_TABLE = "research_report_exports"
_KIND = "study_export"
_LOCK = threading.Lock()


class Build(Write):
    binding: Key
    preview_digest: Key
    acknowledge_privacy: bool = Field(strict=True)


class StudyPackBuilder(ResearchPackV2Builder):
    def __init__(self, s, qid, *, expected="", version=None):
        super().__init__(**s.owner)
        if not self.settings.research_pack_active:
            raise Conflict("当前工作区尚未启用研究包")
        self.store = s
        self.qid = qid
        self.expected = expected
        self.version = version
        self.scope = ResearchPackV2Scope("project", [s.research_id])

    def _lineage_scope(self, scope, source_research_ids):
        return {"generation": 1, "parent_pack_ids": [], "parent_checksums": {}}

    @staticmethod
    def _skill_v2(manifest):
        return "# 只读研究资料\n\n本副本仅供阅读与追溯，不能授权执行、启用服务或唤醒研究。\n"

    @staticmethod
    def _readme_v2(manifest, overview):
        return "# 科研专题报告\n\n请阅读 study/report.md。清单为 study/report.json，表格为 study/tables.json。\n"

    def collect_scope(self, scope, *, profile, refresh):
        if scope != self.scope or profile != "strict":
            raise Conflict("研究包范围不符")
        view = study_report.project(self.store, self.qid)
        if self.expected and view["binding"] != self.expected:
            raise Conflict("依据或范围已变化，请刷新报告")
        if self.version is not None:
            require_version(view["revision"], self.version)
        obj = study_transfer.portable(view)
        self.revision = view["revision"]
        self.appendix = obj
        self.marker = study_transfer.marker(obj)
        masked = "study-" + obj.source.split(":")[-1][:32]
        counts = {
            "projects": 1,
            "questions": len(obj.chapters),
            "tables": sum(len(x.tables) for x in obj.chapters),
            "paper_references": sum(len(x.papers) for x in obj.chapters),
            "steps": sum(len(x.steps) for x in obj.chapters),
            "attempts": sum(len(x.attempts) for x in obj.chapters),
        }
        empty = {
            key: []
            for key in (
                "activities",
                "artifacts",
                "checkpoints",
                "conflicts",
                "episodes",
                "events",
                "evidence",
                "experiences",
                "findings",
                "knowledge_links",
                "papers",
                "hypotheses",
                "experiments",
                "resolutions",
                "wiki_pages",
            )
        }
        return {
            **empty,
            "counts": counts,
            "projects": [
                {
                    "research_id": masked,
                    "title": "科研专题报告",
                    "status": "archived",
                    "description": "只读副本，引用位置以报告清单为准。",
                }
            ],
            "source_digest": obj.source,
            "source_research_ids": [self.store.research_id],
            "artifact_files": study_transfer.files(obj),
            "study_report": self.marker,
            "compatibility_report": {
                "automatic_execution_allowed": False,
                "required_tools": [],
                "mcp_tools": [],
            },
            "privacy_report": {
                "profile": profile,
                "exclusions": {"full_text": counts["paper_references"]},
                "missing": obj.missing,
                "automatic_execution_allowed": False,
            },
            "lint": {"issues": []},
            "dependency_counts": {},
            "durability_counts": {},
            "routing_counts": {},
        }

    def _materialize_v2(self, root, pack_id, collected, *, scope, **opts):
        # The live export is still bound to its real project in the store. Never embed that id.
        ids = [collected["projects"][0]["research_id"]]
        return super()._materialize_v2(
            root,
            pack_id,
            dict(collected, source_research_ids=ids),
            scope=ResearchPackV2Scope("project", ids),
            **opts,
        )


def preview(s, qid="", *, binding):
    builder = StudyPackBuilder(s, qid, expected=binding)
    p = builder.preview_scope(builder.scope)
    return {
        **p.to_dict(),
        "preview_digest": builder.marker["digest"],
        "revision": builder.revision,
        "readable": study_transfer.markdown(builder.appendix),
        "missing": builder.appendix.missing,
    }


def build(s, qid, cmd: Build):
    if not cmd.acknowledge_privacy:
        raise Conflict("请先查看移交范围")
    request = {**cmd.model_dump(), "question": qid}
    with _LOCK:
        builder = StudyPackBuilder(
            s, qid, expected=cmd.binding, version=cmd.expected_revision
        )
        p = builder.preview_scope(builder.scope)
        if not p.export_ready or builder.marker["digest"] != cmd.preview_digest:
            raise Conflict("请重新预览本次移交范围")
        with s.transaction() as db:
            previous = prior(db, s.scope, cmd.operation_id, _KIND, request)
        if previous:
            export = ResearchPackStore.get_export(previous["pack_id"], **s.owner)
            if not export or not ResearchPackStore.archive_file(
                export, workdir=s.workdir
            ):
                raise Conflict("原副本已失效")
            return previous
        export = builder.build_scope(
            builder.scope, expected_source_digest=cmd.binding, acknowledge_privacy=True
        )
        if (
            export.status != "completed"
            or export.manifest.get("study_report") != builder.marker
        ):
            raise Conflict("本次研究包未完成")
        result = {
            "pack_id": export.pack_id,
            "archive_name": export.archive_name,
            "sha256": export.archive_sha256,
            "created_at": export.completed_at,
        }
        with s.transaction(write=True) as db:
            if old := prior(db, s.scope, cmd.operation_id, _KIND, request):
                return old
            existing = s.one(db, _TABLE, "pack_id=?", export.pack_id, required=False)
            if not existing:
                insert(
                    db,
                    _TABLE,
                    s.scope,
                    pack_id=export.pack_id,
                    question_id=qid,
                    binding=cmd.binding,
                    operation=cmd.operation_id,
                    created=time.time(),
                )
            elif existing["binding"] != cmd.binding or existing["question_id"] != qid:
                raise Conflict("副本范围与预览不一致")
            receipt(db, s.scope, cmd.operation_id, _KIND, request, result)
        if not ResearchPackStore.archive_file(export, workdir=s.workdir):
            raise Conflict("生成期间依据已变化，停止下载")
        return result


def allowed(export, workdir, path):
    if not workdir:
        return False
    s = DecisionStore(
        export.tenant_id,
        export.user_id,
        export.workspace_id,
        export.research_id,
        str(workdir),
    )
    try:
        with s.transaction() as db:
            record = s.one(db, _TABLE, "pack_id=?", export.pack_id)
        if (
            record["binding"] != export.source_digest
            or _sha256_file(path) != export.archive_sha256
        ):
            return False
        builder = StudyPackBuilder(s, record["question_id"], expected=record["binding"])
        builder.collect_scope(builder.scope, profile="strict", refresh=False)
        return builder.marker == export.manifest["study_report"]
    except study_report.followups.UNAVAILABLE:
        return False
