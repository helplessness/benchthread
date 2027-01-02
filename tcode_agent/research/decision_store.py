"""Scoped transactions, immutable records and replay receipts for research decisions."""
from __future__ import annotations

import json
import re
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from . import wake
from .config import load_research_settings
from .decision_schema import SCOPE_COLUMNS, SCOPE_WHERE
from .models import canonical_json, sha256_text, utc_now_iso
from .schema import schema_version
from .store import ResearchEventStore


def digest(value: Any) -> str:
    return sha256_text(canonical_json(value))


def uid(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex}"


def root_key(workdir: str | None) -> str:
    return digest(str(Path(load_research_settings()._base(workdir)).resolve()))


class Conflict(ValueError):
    """An optimistic precondition or stable operation binding no longer holds."""


def require_version(actual: int, expected: int | None) -> None:
    if type(expected) is not int or actual != expected:
        raise Conflict(f"记录已变化，请刷新后核对（当前版本 {actual}）")


_FACT_CHANGES = {
    "research_decision_inputs": "material",
    "research_observations": "observation",
    "research_plans": "plan",
    "research_questions": "question",
    "research_execution_offers": "dispatch",
    "research_review_notes": "review",
}


def insert(db: sqlite3.Connection, table: str, scope: tuple, **fields) -> int:
    """Column names must be supplied by the storage code, never by a request."""
    values = (*scope, *fields.values())
    result = db.execute(
        f"INSERT INTO {table}({SCOPE_COLUMNS},{','.join(fields)}) VALUES({','.join('?' for _ in values)})",
        values,
    )
    # Derived audit records are written by the analysis pass itself. Their
    # underlying input or job already wakes the owner when it changes.
    audit = table == "research_review_notes" and fields.get("kind") in {
        "finding_use","follow_review","question_readings","question_analysis","check_design",
        "check_first","check_later","check_excluded",
    }
    if table in _FACT_CHANGES and not audit:
        wake.stage(db, _FACT_CHANGES[table], scope, result.lastrowid)
    return result.lastrowid


def prior(db, scope, operation_id, kind, request) -> dict | None:
    if not re.fullmatch(r"[A-Za-z0-9_:.\-]{1,160}", operation_id or ""):
        raise ValueError("请提供有效的操作号")
    row = db.execute(
        f"SELECT kind,request_digest,response_ref FROM research_continuation_ops WHERE {SCOPE_WHERE} AND operation_id=?",
        (*scope, operation_id),
    ).fetchone()
    if not row:
        return None
    if row["kind"] != kind or row["request_digest"] != digest(request):
        raise Conflict("同一操作号已用于其他内容，请核对后重新提交")
    return json.loads(row["response_ref"])


def receipt(db, scope, operation_id, kind, request, response, **refs) -> int:
    now = utc_now_iso()
    return insert(db, "research_continuation_ops", scope,
                  operation_id=operation_id, kind=kind, request_digest=digest(request),
                  state="recorded", response_ref=canonical_json(response),
                  created_at=now, updated_at=now, **refs)


@dataclass(frozen=True)
class DecisionStore:
    tenant_id: str
    user_id: str
    workspace_id: str
    research_id: str
    workdir: str

    @property
    def scope(self):
        return self.tenant_id, self.user_id, self.workspace_id, self.research_id

    @property
    def owner(self):
        return dict(tenant_id=self.tenant_id, user_id=self.user_id,
                    workspace_id=self.workspace_id, workdir=self.workdir)

    def prepare_write(self):
        settings = load_research_settings()
        if not self.workdir or not all(self.scope) or not settings.database_path(self.workdir).is_file():
            raise LookupError("课题不可用")
        ResearchEventStore.ensure_initialized(self.workdir, settings=settings)

    @contextmanager
    def transaction(self, *, write=False, allow_archived=False, initial_title="", review=False) -> Iterator[sqlite3.Connection]:
        if not all(self.scope) or not self.workdir:
            raise LookupError("课题不可用")
        settings = load_research_settings()
        if write and review:
            raise ValueError("预览不可写入")
        if initial_title and not write:
            raise ValueError("创建课题必须提交确认")
        if write:
            if initial_title:
                ResearchEventStore.ensure_initialized(self.workdir, settings=settings)
            else:
                self.prepare_write()
            db = ResearchEventStore._connect(self.workdir, settings=settings)
        else:
            db = ResearchEventStore.read_connection(self.workdir, settings=settings)
        if db is None:
            raise LookupError("课题不可用")
        try:
            if review:
                db.execute("PRAGMA temp_store=MEMORY")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            if initial_title:
                from .topic_store import ResearchTopicStore
                if db.execute("SELECT 1 FROM research_project_deletions WHERE tenant_id=? AND user_id=? "
                              "AND workspace_id=? AND research_id_hash=?",
                              (*self.scope[:3], sha256_text(self.research_id))).fetchone():
                    raise Conflict("该课题已删除，请重新确认")
                try:
                    ResearchTopicStore.ensure_project_in_transaction(
                        db, tenant_id=self.tenant_id, user_id=self.user_id, workspace_id=self.workspace_id,
                        title=initial_title, research_id=self.research_id)
                except ValueError as exc:
                    raise Conflict("当前工作区已有课题，请刷新后在该课题中跟踪问题") from exc
            project = db.execute(f"SELECT status FROM research_projects WHERE {SCOPE_WHERE}", self.scope).fetchone()
            if not project:
                raise LookupError("课题不可用")
            if write and project["status"] == "archived" and not allow_archived:
                raise PermissionError("已归档课题仅可查看")
            version = schema_version(db)
            if version < 28:
                raise Conflict("请先完成研究库升级后再查看新记录")
            if version == 28 and review:
                from .decision_schema import empty_review_tables
                empty_review_tables(db)
            binding = db.execute(
                f"SELECT binding_digest FROM research_continuation_ops WHERE {SCOPE_WHERE} AND operation_id='@root'",
                self.scope,
            ).fetchone()
            if binding and binding[0] != root_key(self.workdir):
                raise LookupError("工作区已变化")
            if write and not binding:
                receipt(db, self.scope, "@root", "scope", {}, {}, binding_digest=root_key(self.workdir))
            yield db
            db.commit()
            if write:
                wake.committed(db, workdir=self.workdir)
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def one(self, db, table: str, condition: str, *params, required=True, columns="*"):
        row = db.execute(f"SELECT {columns} FROM {table} WHERE {SCOPE_WHERE} AND {condition}",
                         (*self.scope, *params)).fetchone()
        if row is None and required:
            raise LookupError("记录不存在或当前不可用")
        return dict(row) if row else None

    def question(self, db, question_id, revision=None):
        if revision is None:
            return self.one(db, "research_questions", "question_id=? ORDER BY revision DESC LIMIT 1", question_id)
        return self.one(db, "research_questions", "question_id=? AND revision=?", question_id, revision)

    def policy(self, db, *, required=True):
        return self.one(db, "research_continuations", "1", required=required)

    def decision(self, db, decision_id):
        return self.one(db, "research_route_decisions", "decision_id=?", decision_id)

    def append_decision(self, db, *, kind, body, input_digest, rules_version, question_id="",
                        question_revision=0, continuation_id="", generation=0, plan_revision=0,
                        round_key="", actor="rules", expected_parent=None):
        if continuation_id:
            condition, keys = "generation=? AND round_key=?", (generation, round_key)
        else:
            condition, keys = "question_id=? AND question_revision=? AND continuation_id=''", (question_id, question_revision)
        last = self.one(db, "research_route_decisions", condition + " ORDER BY revision DESC LIMIT 1",
                        *keys, required=False)
        if expected_parent is not None and (not last or last["decision_id"] != expected_parent):
            raise Conflict("已有新的判断或复核，请查看最新版本")
        if last and last["input_digest"] == input_digest and kind in ("evaluate", "question_check", "invalidate"):
            return last, False
        key = uid("decision")
        insert(db, "research_route_decisions", self.scope, decision_id=key, question_id=question_id,
               question_revision=question_revision, continuation_id=continuation_id, generation=generation,
               round_key=round_key, revision=last["revision"] + 1 if last else 1, plan_revision=plan_revision,
               input_digest=input_digest, rules_version=rules_version, kind=kind, body=canonical_json(body),
               supersedes_id=last["decision_id"] if last else "", actor=actor, created_at=utc_now_iso())
        from .provenance import index_inputs
        index_inputs(db, self, body.get("input_ids", []), ("decision", key, last["revision"]+1 if last else 1), kind)
        return self.decision(db, key), True
