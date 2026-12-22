"""Durable, user-private temporary workflow plans."""

from __future__ import annotations

import json
import re
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional

from .. import desktop_scope as desktop
from ..maintenance.paths import write_json
from ..atomic_storage import atomic_write_json, file_transaction
from .clarifications import contract_items
from .input_bindings import request_binding_field
from .models import WorkflowTemplate
from .registry import WorkflowTemplateRegistry


class WorkflowDraftConflict(ValueError):
    def __init__(self, expected: int, actual: int):
        super().__init__(f"草稿已更新到修订 {actual}，本次操作基于修订 {expected}。请核对最新版本后重试。")
        self.expected_revision = expected
        self.actual_revision = actual


class WorkflowDraftStore:
    _ID = re.compile(r"^wfd-[a-f0-9]{12}$")
    _EDITABLE = {"editing"}
    HISTORY_LIMIT = 30

    @staticmethod
    def definition(draft: dict[str, Any]) -> dict[str, Any]:
        # The desktop also advances revision for reservations, dispatch and acceptance.
        # A pre-history draft starts with the one definition we can actually prove.
        return draft.get("definition") or {
            "revision": draft["revision"], "saved_at": draft["updated_at"], "kind": "initial",
        }

    @classmethod
    def view(cls, draft: dict[str, Any], session_id: str = "") -> dict[str, Any]:
        """History is opt-in. Never return another session's unfinished text or inputs."""
        row = {k: v for k, v in draft.items() if k not in ("_history", "_editors")}
        if session_id and draft.get("status") == "editing":
            editor = draft.get("_editors", {}).get(session_id)
            if editor:
                row["editor"] = editor
            if cls._other_unfinished_edit(draft, session_id):
                row["has_other_unfinished_edit"] = True
        return row

    @staticmethod
    def _other_unfinished_edit(draft, session_id):
        return any(sid != session_id and "json_text" in edit
                   for sid, edit in draft.get("_editors", {}).items())

    @classmethod
    def versions(cls, draft: dict[str, Any]) -> list[dict[str, Any]]:
        current = {**cls.definition(draft), "name": draft["name"], "template": draft["template"]}
        return [current, *reversed(draft.get("_history", []))]

    @classmethod
    def version(cls, draft: dict[str, Any], revision: int) -> dict[str, Any]:
        for row in cls.versions(draft):
            if row["revision"] == revision:
                return row
        raise KeyError("找不到该草稿版本，请刷新版本列表。")

    @classmethod
    def _root(cls, workdir: str | Path) -> Path:
        root = Path(workdir).expanduser().resolve() / ".tcode" / "workflow" / "drafts"
        if desktop.managed():
            desktop.scope(workdir)
            desktop.checked(root)
        return root

    @classmethod
    def _path(cls, draft_id: str, workdir: str | Path) -> Path:
        normalized = str(draft_id or "").strip()
        if not cls._ID.fullmatch(normalized):
            raise ValueError("invalid workflow draft_id")
        path = cls._root(workdir) / f"{normalized}.json"
        return desktop.checked(path) if desktop.managed() else path

    @staticmethod
    def _owner_matches(draft: dict[str, Any], user_id: str) -> bool:
        return str(draft.get("owner_user_id") or "") == str(user_id or "")

    @staticmethod
    def validate_template(payload: dict[str, Any]) -> WorkflowTemplate:
        """Draft fields must be displayable and bindable, including stage defaults."""
        template = WorkflowTemplateRegistry.validate_payload(payload)
        for item in [template, *template.stages]:
            contract = item.input_contract
            for group in ("required", "optional"):
                fields = contract.get(group, [])
                if not isinstance(fields, list) or len(contract_items(contract, group)) != len(fields):
                    label = getattr(item, "stage_id", "流程")
                    raise ValueError(f"{label} 的 input_contract.{group} 必须为包含有效字段名的数组。")
            request_binding_field(contract)
        return template

    @classmethod
    def create(
        cls, *, goal: str, template: dict[str, Any], session_id: str,
        user_id: str, model: str, workdir: str | Path,
    ) -> dict[str, Any]:
        validated = cls.validate_template(template).to_dict()
        now = time.time()
        draft = {
            "draft_id": f"wfd-{uuid.uuid4().hex[:12]}",
            "owner_user_id": str(user_id or ""),
            "session_id": str(session_id or ""),
            "name": str(validated.get("display_name") or "临时 Workflow"),
            "goal": str(goal or "").strip(),
            "status": "editing",
            "revision": 1,
            "definition": {"revision": 1, "saved_at": now, "kind": "initial"},
            "model": str(model or ""),
            "template": validated,
            "source_run_id": "",
            "created_at": now,
            "updated_at": now,
        }
        if desktop.managed():
            from .desktop_actions import writing
            with writing(workdir) as owner:
                desktop.require(user_id == owner["user_id"] and not cls._path(draft["draft_id"], workdir).exists())
                desktop.session_record(session_id, directory=workdir)
                draft["desktop_scope"] = owner
                cls._write(draft, workdir)
        else:
            cls._write(draft, workdir)
        return draft

    @classmethod
    def _write(cls, draft: dict[str, Any], workdir: str | Path) -> None:
        path = cls._path(str(draft.get("draft_id") or ""), workdir)
        path.parent.mkdir(parents=True, exist_ok=True)
        if desktop.managed():
            write_json(path, draft)
        else:
            atomic_write_json(path, draft, trailing_newline=True)

    @classmethod
    def get(cls, draft_id: str, *, user_id: str, workdir: str | Path) -> Optional[dict[str, Any]]:
        draft = cls.load_record(draft_id, user_id=user_id, workdir=workdir)
        return cls.view(draft) if draft else None

    @classmethod
    def load_record(cls, draft_id: str, *, user_id: str, workdir: str | Path) -> Optional[dict[str, Any]]:
        path = cls._path(draft_id, workdir)
        try:
            draft = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        if desktop.managed() and (not isinstance(draft, dict) or draft.get("draft_id") != draft_id
                or draft.get("desktop_scope") != desktop.scope(workdir) or draft.get("deleted")):
            return None
        return draft if (isinstance(draft, dict) and draft.get("draft_id") == draft_id
                         and cls._owner_matches(draft, user_id)) else None

    @classmethod
    @contextmanager
    def locked(cls, draft_id: str, *, user_id: str, workdir: str | Path,
               expected_revision: int | None = None) -> Iterator[dict[str, Any]]:
        """Hold the same sidecar across the version check, snapshot and write."""
        path = cls._path(draft_id, workdir)
        if desktop.managed():
            raise ValueError("desktop_action_required")
        if not path.parent.is_dir():
            raise KeyError(f"workflow draft not found: {draft_id}")
        with file_transaction(path):
            draft = cls.load_record(draft_id, user_id=user_id, workdir=workdir)
            if draft is None:
                raise KeyError(f"workflow draft not found: {draft_id}")
            actual = int(draft["revision"])
            if expected_revision is not None and expected_revision != actual:
                raise WorkflowDraftConflict(expected_revision, actual)
            yield draft

    @classmethod
    def list(cls, *, user_id: str, workdir: str | Path, session_id: str = "") -> list[dict[str, Any]]:
        drafts: list[dict[str, Any]] = []
        for path in cls._root(workdir).glob("wfd-*.json"):
            try:
                draft = cls.load_record(path.stem, user_id=user_id, workdir=workdir)
            except (OSError, ValueError):
                continue
            if draft:
                drafts.append(cls.view(draft, session_id))
        return sorted(drafts, key=lambda item: float(item.get("updated_at") or 0), reverse=True)

    @classmethod
    def update(
        cls, draft_id: str, *, template: dict[str, Any], name: str,
        user_id: str, workdir: str | Path, expected_revision: int,
        session_id: str = "", inputs: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        with cls.locked(draft_id, user_id=user_id, workdir=workdir, expected_revision=expected_revision) as draft:
            cls.update_locked(draft, template=template, name=name, workdir=workdir,
                              expected_revision=expected_revision, session_id=session_id, inputs=inputs)
            return cls.view(draft, session_id)

    @classmethod
    def edit_locked(cls, draft, payload, *, workdir, action):
        values = dict(workdir=workdir, expected_revision=payload.expected_revision, session_id=payload.session_id or "")
        if action == "autosave":
            return cls.autosave_locked(draft, json_text=payload.json_text, inputs=payload.inputs, **values)
        if action == "restore":
            return cls.restore_locked(draft, revision=payload.revision, **values)
        return cls.update_locked(draft, template=payload.template, name=payload.name, inputs=payload.inputs, **values)

    @classmethod
    def update_locked(
        cls, draft: dict[str, Any], *, template: dict[str, Any], name: str,
        workdir: str | Path, expected_revision: int,
        session_id: str = "", inputs: dict[str, str] | None = None,
        restored_from: int | None = None,
    ) -> dict[str, Any]:
        cls.check_editable(draft, expected_revision)
        validated = cls.validate_template(template).to_dict()
        return cls._save_edit(draft, workdir, session_id, inputs, template=validated, name=name,
                              kind="restore" if restored_from is not None else "manual",
                              restored_from=restored_from)

    @classmethod
    def check_editable(cls, draft: dict[str, Any], expected_revision: int) -> None:
        if expected_revision != draft["revision"]:
            raise WorkflowDraftConflict(expected_revision, draft["revision"])
        if (draft.get("reservation") or draft.get("source_run_id") or draft.get("deleted")
                or draft["status"] not in cls._EDITABLE):
            raise ValueError("草稿已确认，无法继续保存编辑。")

    @classmethod
    def check_editor(cls, draft, session_id):
        # Confirming seals the shared draft and drops every session's recovery buffer.
        if cls._other_unfinished_edit(draft, session_id):
            raise ValueError("其他会话有未完成的编辑。请回到原会话修正或放弃编辑后再运行。")
        editor = draft.get("_editors", {}).get(session_id)
        if editor and ("json_text" in editor or editor["base_revision"] != cls.definition(draft)["revision"]):
            raise ValueError("请先修正或放弃尚未通过校验的编辑。")

    @classmethod
    def autosave_locked(cls, draft, *, workdir, expected_revision, session_id, json_text, inputs):
        """Incomplete text is recoverable but never used as the execution template."""
        cls.check_editable(draft, expected_revision)
        template, error = None, ""
        if json_text is not None:
            try:
                raw = json.loads(json_text)
                # Reject non-finite values before they can make the JSON API unreadable.
                json.dumps(raw, allow_nan=False)
                template = cls.validate_template(raw).to_dict()
            except (json.JSONDecodeError, RecursionError):
                error = "JSON 格式不完整，请检查引号、逗号和括号。"
            except ValueError as exc:
                error = str(exc) or "节点契约校验失败。"
        return cls._save_edit(draft, workdir, session_id, inputs, template=template, kind="auto",
                              unfinished={"json_text": json_text, "error": error} if error else {})

    @classmethod
    def restore_locked(cls, draft, *, workdir, expected_revision, session_id, revision):
        cls.check_editable(draft, expected_revision)
        if revision == cls.definition(draft)["revision"]:
            raise ValueError("该版本已经是当前版本。")
        source = cls.version(draft, revision)
        return cls.update_locked(draft, workdir=workdir, expected_revision=expected_revision,
                                 template=source["template"], name=source["name"], session_id=session_id,
                                 inputs={}, restored_from=revision)

    @classmethod
    def _save_edit(cls, draft, workdir, session_id, inputs, *, template, kind, name="",
                   restored_from=None, unfinished=None):
        # One atomic replacement publishes the new head, its predecessor and recovery text.
        definition = cls.definition(draft)
        editors = draft.get("_editors", {})
        prior = editors.get(session_id, {})
        if inputs is None:
            inputs = prior.get("inputs", {})
        if (inputs or unfinished) and not session_id:
            raise ValueError("请先选择会话。")
        stamp = time.time()
        revision = draft["revision"] + 1
        label = str(name or (template or {}).get("display_name") or draft["name"]).strip()
        # Dict equality identifies False with 0. JSON contract types must stay distinct.
        changed = template is not None and (
            kind == "restore" or label != draft["name"]
            or json.dumps(template, sort_keys=True) != json.dumps(draft["template"], sort_keys=True))
        if changed:
            history = draft.get("_history", [])
            history.append({**definition, "name": draft["name"], "template": draft["template"]})
            definition = {"revision": revision, "saved_at": stamp, "kind": kind}
            if restored_from is not None:
                definition["restored_from"] = restored_from
            # Keep the original plus the latest edits, without storing any runtime state.
            if len(history) > cls.HISTORY_LIMIT:
                history = [history[0], *history[1 - cls.HISTORY_LIMIT:]]
            draft.update(name=label, template=template, _history=history)
        editor = {}
        if inputs or unfinished:
            editor = {"inputs": inputs, "base_revision": definition["revision"], **(unfinished or {})}
        if not changed and prior == editor:
            return draft
        if editor:
            editors[session_id] = editor
            draft["_editors"] = editors
        else:
            editors.pop(session_id, None)
        draft.update(revision=revision, definition=definition, updated_at=stamp)
        cls._write(draft, workdir)
        return draft

    @classmethod
    def transition(
        cls, draft_id: str, *, status: str, user_id: str, workdir: str | Path,
        source_run_id: str = "", expected_run_id: str = "", expected_status: str = "",
        saved_template: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with cls.locked(draft_id, user_id=user_id, workdir=workdir) as draft:
            # A list refresh may have read the previous run just before a restart.
            if ((expected_run_id and draft["source_run_id"] != expected_run_id)
                    or (expected_status and draft["status"] != expected_status)):
                return cls.view(draft)
            if saved_template is not None:
                draft["saved_template"] = saved_template
            return cls.transition_locked(draft, status=status, source_run_id=source_run_id, workdir=workdir)

    @classmethod
    def transition_locked(
        cls, draft: dict[str, Any], *, status: str, workdir: str | Path, source_run_id: str = "",
    ) -> dict[str, Any]:
        if desktop.managed():
            raise ValueError("desktop_action_required")
        draft.setdefault("definition", cls.definition(draft))
        if status != "editing":
            draft.pop("_editors", None)
        draft.update(status=status, updated_at=time.time())
        if source_run_id:
            draft["source_run_id"] = source_run_id
        cls._write(draft, workdir)
        return cls.view(draft)

    @classmethod
    def delete(cls, draft_id: str, *, user_id: str, workdir: str | Path,
               expected_revision: int | None = None) -> bool:
        try:
            with cls.locked(draft_id, user_id=user_id, workdir=workdir, expected_revision=expected_revision):
                cls._path(draft_id, workdir).unlink(missing_ok=True)
        except KeyError:
            return False
        return True

