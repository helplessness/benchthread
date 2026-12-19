from __future__ import annotations

import os
import posixpath
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Optional

from ..runtime.desktop_permissions import ApprovalReview, approval_allowed, has_full_access
from ..runtime.sandbox.workspace_protection import (
    hidden_workspace_paths,
    read_only_workspace_paths,
    workspace_path_matches,
)
from .base import ToolContext


_TRUE_VALUES = {"1", "true", "yes", "on"}
_FALSE_VALUES = {"0", "false", "no", "off"}


@dataclass(frozen=True)
class WorkspacePathDecision:
    raw_path: str
    host_path: Path
    display_path: str
    relative_path: str
    container_path: str
    guarded: bool
    blocked: bool = False
    reason: str = ""
    metadata: dict[str, object] = field(default_factory=dict)
    host_access: bool = False
    needs_approval: bool = False


def missing_read_metadata(decision: WorkspacePathDecision) -> dict[str, object]:
    """Preserve a real ENOENT without projecting a native job or host path."""
    meta = decision.metadata
    rel = decision.relative_path
    if (decision.blocked or not rel or rel != meta.get("relative_path")
            or rel.startswith("/") or ".." in Path(rel).parts or meta.get("external_mount")):
        return meta
    display = f"「{rel}」" if re.fullmatch(r"[\w./ ()-]{1,180}", rel) else ""
    # A missing destination is recoverable. Do not set the terminal
    # workspace_file_missing signal used by required goal inputs.
    return {**meta, "read_error_kind": "not_found",
            "user_error": f"读取时工作区文件{display}不存在。此结果仅说明读取时的状态。"}


def _conditional_create_start(messages, request_id, paths):
    """Only accept reads from the current host-bound goal and instruction revision."""
    if not request_id:
        return None
    start = boundary = None
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if getattr(message, "role", "") != "user":
            continue
        meta = getattr(message, "metadata", None) or {}
        if meta.get("internal") is not True:
            break
        if meta.get("purpose") in {"turn_budget_boundary", "tool_budget_boundary"}:
            continue
        if (meta.get("purpose") != "goal_continuation" or not meta.get("goal_id")
                or not meta.get("goal_round_id") or meta.get("superseded_by_guidance")
                or not meta.get("goal_read_before_create") or meta["goal_read_before_create"] not in paths):
            break
        key = (meta["goal_id"], meta.get("goal_revision"), meta.get("goal_guidance_version"),
               meta["goal_read_before_create"])
        if (start is None and meta["goal_round_id"] != request_id) or (start is not None and key != boundary):
            break
        start, boundary = index, key
    return start


def write_mode_after_read(context: ToolContext, decision: WorkspacePathDecision) -> str | None:
    """Return w/x for permitted writes, read_required for a missing step, None for redirection."""
    if decision.blocked:
        return None
    requested = _requested_workspace_relative_path(decision.raw_path, _workdir_from_context(context))
    messages = getattr(context, "messages", None) or []
    start = _conditional_create_start(messages, (getattr(context, "extra", None) or {}).get("request_id"),
                                      (requested, decision.relative_path))
    if start is not None and requested and requested != decision.relative_path:
        return None
    for message in reversed(messages if start is None else messages[start:]):
        role = getattr(message, "role", "")
        if role == "user" and not (getattr(message, "metadata", None) or {}).get("internal"):
            break
        if role != "tool":
            continue
        for call in reversed(getattr(message, "tool_calls", None) or []):
            metadata = getattr(call, "metadata", None) or {}
            relative = metadata.get("relative_path")
            if (not relative or relative not in (requested, decision.relative_path)
                    or metadata.get("execution_skipped") or metadata.get("synthetic")):
                continue
            same_target = relative == decision.relative_path and all(
                metadata.get(k) == decision.metadata.get(k) for k in
                ("workspace", "host_path", "container_path", "desktop_root_id", "desktop_grant_id"))
            state = getattr(call.state, "value", call.state)
            if same_target and call.tool_name == "write" and state == "completed" and not call.error:
                return "w" if start is None else "read_required"
            if call.tool_name == "read" and state == "error" and metadata.get("read_error_kind") == "not_found":
                if start is not None and (not call.error or not call.call_id or metadata.get("human_review_required")):
                    return "read_required"
                return "x" if same_target else None
            if start is not None and call.tool_name == "read":
                return "read_required"
    return "w" if start is None else "read_required"


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in _TRUE_VALUES:
        return True
    if value in _FALSE_VALUES:
        return False
    return default


def _workdir_from_context(context: Optional[ToolContext]) -> Path:
    extra = getattr(context, "extra", None) if context is not None else None
    if isinstance(extra, dict):
        workdir = str(extra.get("workdir", "") or "").strip()
        if workdir:
            return Path(workdir).expanduser().resolve(strict=False)
    return Path(os.environ.get("TCODE_WORKDIR") or os.getcwd()).expanduser().resolve(strict=False)


def _container_root() -> str:
    return str(os.environ.get("TCODE_SANDBOX_CONTAINER_WORKDIR", "/workspace") or "/workspace").rstrip("/") or "/workspace"


def _inside(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except Exception:
        return False


def _guard_enabled(context: Optional[ToolContext]) -> bool:
    if os.environ.get("TCODE_DESKTOP_MANAGED") == "1":
        return True
    from ..runtime.sandbox.base import strict_isolation_enabled

    if strict_isolation_enabled():
        return True
    raw = os.environ.get("TCODE_WORKSPACE_IO_GUARD")
    if raw is not None:
        value = raw.strip().lower()
        if value in _FALSE_VALUES or value in {"disabled", "off"}:
            return False
        if value in _TRUE_VALUES or value in {"always", "strict"}:
            return True

    try:
        from ..runtime.sandbox import sandbox_session_enabled

        return bool(sandbox_session_enabled(context))
    except Exception:
        return False


def _operation_allowed_outside_workspace(operation: str) -> bool:
    if os.environ.get("TCODE_DESKTOP_MANAGED") == "1":
        return False
    op = str(operation or "").strip().lower()
    if op in {"read", "search", "list", "glob", "grep"}:
        return _env_bool("TCODE_WORKSPACE_IO_ALLOW_EXTERNAL_READ", default=False)
    if op in {"write", "edit", "delete"}:
        return _env_bool("TCODE_WORKSPACE_IO_ALLOW_EXTERNAL_WRITE", default=False)
    return False


def _read_only_workspace_roots(context: Optional[ToolContext]) -> list[Path]:
    extra = getattr(context, "extra", None) if context is not None else None
    resources = extra.get("resource_context") if isinstance(extra, dict) else None
    workspace = resources.get("_workspace") if isinstance(resources, dict) else None
    raw_paths = workspace.get("read_only_paths") if isinstance(workspace, dict) else None
    if not isinstance(raw_paths, list):
        return []
    roots: list[Path] = []
    for value in raw_paths:
        text = str(value or "").strip()
        if text:
            roots.append(Path(text).expanduser().resolve(strict=False))
    return roots


def _resolve_host_path(raw_path: str, workdir: Path) -> Path:
    raw = str(raw_path or "").strip()
    container_root = _container_root()
    if raw == container_root:
        return workdir
    if raw.startswith(f"{container_root}/"):
        rel = raw[len(container_root) + 1 :]
        return (workdir / rel).expanduser().resolve(strict=False)
    candidate = Path(raw).expanduser()
    if candidate.is_absolute():
        return candidate.expanduser().resolve(strict=False)
    return (workdir / candidate).expanduser().resolve(strict=False)


def _requested_workspace_relative_path(raw_path: str, workdir: Path) -> str:
    raw = str(raw_path or "").strip()
    if not raw:
        return ""
    container_root = _container_root()
    normalized_container = posixpath.normpath(raw.replace("\\", "/"))
    if normalized_container == container_root:
        return ""
    if normalized_container.startswith(f"{container_root}/"):
        candidate = normalized_container[len(container_root) + 1 :]
    else:
        expanded = os.path.expanduser(raw)
        if os.path.isabs(expanded):
            try:
                candidate = (
                    Path(os.path.abspath(expanded))
                    .relative_to(workdir)
                    .as_posix()
                )
            except Exception:
                return ""
        else:
            candidate = posixpath.normpath(expanded.replace("\\", "/"))
    normalized = posixpath.normpath(candidate.replace("\\", "/"))
    if normalized in {"", ".", ".."} or normalized.startswith("../"):
        return ""
    return normalized


def workspace_platform_path_access(
    path: str | Path,
    context: Optional[ToolContext],
) -> str:
    if not _guard_enabled(context):
        return ""
    workdir = _workdir_from_context(context)
    raw = os.path.abspath(os.path.expanduser(str(path)))
    try:
        relative = Path(raw).relative_to(workdir).as_posix()
    except Exception:
        return ""
    if workspace_path_matches(relative, hidden_workspace_paths()):
        return "hidden"
    if workspace_path_matches(relative, read_only_workspace_paths()):
        return "read_only"
    return ""


def _platform_workspace_path_block(
    raw_path: str,
    workdir: Path,
    *,
    guarded: bool,
    operation: str,
) -> WorkspacePathDecision | None:
    requested_rel = _requested_workspace_relative_path(raw_path, workdir)
    if not guarded or not requested_rel:
        return None

    hidden_root = workspace_path_matches(
        requested_rel,
        hidden_workspace_paths(),
    )
    read_only_root = workspace_path_matches(
        requested_rel,
        read_only_workspace_paths(),
    )
    operation_name = operation.strip().lower()
    if not hidden_root and not (
        read_only_root and operation_name in {"write", "edit", "delete"}
    ):
        return None

    host_path = _resolve_host_path(raw_path, workdir)
    rel, container = _relative_and_container(host_path, workdir)
    display_path = container or host_path.as_posix()
    if hidden_root:
        root = hidden_root
        access = "hidden"
        reason = (
            f"Workspace IO blocked: {display_path} belongs to platform "
            "control data and is not visible to Agent tools."
        )
    else:
        root = read_only_root
        access = "read_only"
        reason = (
            f"Workspace IO blocked: {display_path} is platform "
            "configuration and is read-only inside Agent sessions."
        )
    return WorkspacePathDecision(
        raw_path=str(raw_path or ""),
        host_path=host_path,
        display_path=display_path,
        relative_path=rel,
        container_path=container,
        guarded=guarded,
        blocked=True,
        reason=reason,
        metadata={
            "workspace_io_guarded": True,
            "workspace_io_blocked": True,
            "workspace": workdir.as_posix(),
            "host_path": host_path.as_posix(),
            "container_path": container,
            "platform_control_path": root,
            "platform_path_access": access,
        },
    )


def _relative_and_container(host_path: Path, workdir: Path) -> tuple[str, str]:
    try:
        rel = host_path.relative_to(workdir).as_posix()
    except Exception:
        return "", ""
    container_root = _container_root()
    container = container_root if not rel else f"{container_root}/{rel}"
    return rel, container


def _external_mount_entries(context: Optional[ToolContext]) -> list[dict[str, object]]:
    extra = getattr(context, "extra", None) if context is not None else None
    resource_context = extra.get("resource_context") if isinstance(extra, dict) else None
    if not isinstance(resource_context, dict):
        return []
    mounts = resource_context.get("external_mounts")
    if not isinstance(mounts, list):
        return []
    entries = [dict(item) for item in mounts if isinstance(item, dict)]
    return sorted(
        entries,
        key=lambda item: len(str(item.get("container_path") or "").rstrip("/")),
        reverse=True,
    )


def _container_candidate_for_raw_path(raw_path: str) -> str:
    raw = str(raw_path or "").strip()
    if not raw:
        return ""
    root = _container_root()
    if raw == root or raw.startswith(f"{root}/"):
        return raw
    if raw.startswith("./.external/"):
        return f"{root}/{raw[2:]}"
    if raw.startswith(".external/"):
        return f"{root}/{raw}"
    return ""


def _external_mount_for_path(
    raw_path: str,
    context: Optional[ToolContext],
) -> tuple[Path, str, dict[str, object]] | None:
    container_candidate = _container_candidate_for_raw_path(raw_path)
    raw = str(raw_path or "").strip()
    host_candidate: Path | None = None
    if raw:
        candidate = Path(raw)
        if candidate.is_absolute() and not container_candidate:
            host_candidate = candidate.expanduser().resolve(strict=False)

    for item in _external_mount_entries(context):
        source_text = str(item.get("source_path") or "").strip()
        container_path = str(item.get("container_path") or "").strip().rstrip("/")
        if not source_text or not container_path:
            continue
        source = Path(source_text).expanduser().resolve(strict=False)

        if container_candidate:
            if container_candidate == container_path:
                return source, container_path, item
            prefix = f"{container_path}/"
            if container_candidate.startswith(prefix):
                rel = container_candidate[len(prefix) :]
                return (source / rel).resolve(strict=False), container_candidate, item

        if host_candidate is not None:
            try:
                rel_path = host_candidate.relative_to(source)
            except Exception:
                continue
            rel = "" if not rel_path.parts else rel_path.as_posix()
            mapped_container = container_path if not rel else f"{container_path}/{rel}"
            return host_candidate, mapped_container, item

    return None


def _external_container_for_host_path(
    host_path: Path,
    context: Optional[ToolContext],
) -> str:
    target = Path(host_path).expanduser().resolve(strict=False)
    for item in _external_mount_entries(context):
        source_text = str(item.get("source_path") or "").strip()
        container_path = str(item.get("container_path") or "").strip().rstrip("/")
        if not source_text or not container_path:
            continue
        source = Path(source_text).expanduser().resolve(strict=False)
        try:
            rel_path = target.relative_to(source)
        except Exception:
            continue
        rel = "" if not rel_path.parts else rel_path.as_posix()
        return container_path if not rel else f"{container_path}/{rel}"
    return ""


def resolve_workspace_io_path(
    raw_path: str,
    context: Optional[ToolContext],
    *,
    tool_id: str,
    operation: str,
) -> WorkspacePathDecision:
    workdir = _workdir_from_context(context)
    guarded = _guard_enabled(context)
    desktop_file = os.environ.get("TCODE_DESKTOP_MANAGED") == "1" and tool_id in {
        "read", "write", "edit", "glob", "grep",
    }
    full = desktop_file and has_full_access(context)
    if os.environ.get("TCODE_DESKTOP_MANAGED") == "1" and tool_id in {"read","write","edit","glob","grep","artifact_import","artifact_upload","environment_prepare"}:
        from ..server import project_files, project_roots
        from fastapi import HTTPException
        project = project_files.tool_inventory(getattr(context, "extra", None) or {})
        raw = str(raw_path or ".")
        if project:
            managed = project_roots.managed_input_relative(raw, workdir)
            # Keep the sandbox worker on its existing private /workspace path;
            # root grants are selected here, then independently rechecked at launch.
            if raw == "/workspace" or raw.startswith("/workspace/"):
                raw = raw[len("/workspace"):].lstrip("/") or "."
            elif Path(raw).is_absolute() and Path(raw).is_relative_to(workdir):
                raw = Path(raw).relative_to(workdir).as_posix()
            if managed is not None:
                blocked = _platform_workspace_path_block(managed, workdir, guarded=guarded, operation=operation)
                if blocked:
                    return blocked
                if operation in {"write", "edit", "delete"}:
                    return WorkspacePathDecision(raw, workdir/managed, raw, managed, "", True, True, "托管输入文件只读")
                # Retain the receipt's lexical path; the native copier opens each entry without following links.
                container = "/workspace/" + managed
                return WorkspacePathDecision(raw, workdir/managed, container, managed, container, True,
                                             metadata={"workspace_io_guarded": True, "relative_path": managed, "container_path": container, "managed_input": True})
        candidate = Path(raw).expanduser()
        outside_project = desktop_file and candidate.is_absolute() and not any(
            candidate.is_relative_to(root["path"]) for root in (project or {}).get("roots", [])
        )
        if not outside_project and project_roots.uses_project_root(project, raw):
            try:
                grant, rel = project_roots.resolve(
                    project, "" if raw == "." else raw, write=operation in {"write","edit","delete"},
                    environment=tool_id == "environment_prepare",
                )
            except HTTPException as exc:
                return WorkspacePathDecision(raw, workdir, raw, "", "", True, True, str(exc.detail))
            blocked = _platform_workspace_path_block(rel, workdir, guarded=guarded, operation=operation)
            if blocked:
                return blocked
            # Use a managed placeholder path, never hand a host root to a fallback tool.
            display = str(Path(Path(grant["path"]).name) / rel)
            target = (workdir / rel).resolve(strict=False)
            if not target.is_relative_to(workdir) or (operation in {"write","edit","delete"} and
                    any(_inside(target, ro) for ro in _read_only_workspace_roots(context))):
                return WorkspacePathDecision(raw, workdir, display, rel, "", True, True, "该项目路径不可写或已变更")
            if full:
                host_root = Path(grant["path"])
                host_target = (host_root / rel).resolve(strict=False)
                if not project_files.available(grant) or not host_target.is_relative_to(host_root):
                    return WorkspacePathDecision(raw, workdir, display, rel, "", True, True, "该项目路径不可访问或已变更")
                return WorkspacePathDecision(raw, host_target, str(host_target), rel, "", True, host_access=True)
            path = "/workspace" + ("/" + rel if rel else "")
            return WorkspacePathDecision(raw, target, display, rel, path, True, metadata={
                "workspace_io_guarded": True, "relative_path": rel, "container_path": path,
                "desktop_root_id":grant["root_id"], "desktop_grant_id":grant["grant_id"]})
    platform_block = _platform_workspace_path_block(
        str(raw_path or ""),
        workdir,
        guarded=guarded,
        operation=operation,
    )
    if platform_block is not None:
        return platform_block

    external_mount = None if os.environ.get("TCODE_DESKTOP_MANAGED") == "1" else _external_mount_for_path(str(raw_path or ""), context)
    if external_mount is not None:
        host_path, container, item = external_mount
        metadata: dict[str, object] = {
            "workspace_io_guarded": guarded,
            "workspace": workdir.as_posix(),
            "host_path": host_path.as_posix(),
            "container_path": container,
            "external_mount": True,
            "source_path": str(item.get("source_path") or ""),
            "read_only": bool(item.get("read_only", True)),
        }
        if bool(item.get("workspace_input")):
            metadata["read_only_scientific_input"] = True
        if operation.strip().lower() in {"write", "edit", "delete"} and bool(item.get("read_only", True)):
            reason = (
                f"Workspace IO blocked: {container} is a read-only scientific input. "
                "Write derived artifacts under the run workspace outputs directory."
                if bool(item.get("workspace_input"))
                else (
                    f"Workspace IO blocked: {container} is a read-only external mount. "
                    "Copy it into the workspace first if it must be modified."
                )
            )
            return WorkspacePathDecision(
                raw_path=str(raw_path or ""),
                host_path=host_path,
                display_path=container,
                relative_path="",
                container_path=container,
                guarded=guarded,
                blocked=True,
                reason=reason,
                metadata={**metadata, "workspace_io_blocked": True},
            )
        return WorkspacePathDecision(
            raw_path=str(raw_path or ""),
            host_path=host_path,
            display_path=container,
            relative_path="",
            container_path=container,
            guarded=guarded,
            metadata=metadata,
        )

    host_path = _resolve_host_path(raw_path, workdir)
    resolved_block = _platform_workspace_path_block(str(host_path), workdir, guarded=guarded, operation=operation)
    if resolved_block is not None:
        return resolved_block
    inside = _inside(host_path, workdir)
    rel, container = _relative_and_container(host_path, workdir)
    display_path = container if guarded and container else host_path.as_posix()

    operation_name = operation.strip().lower()
    if operation_name in {"write", "edit", "delete"}:
        for read_only_root in _read_only_workspace_roots(context):
            if not _inside(host_path, read_only_root):
                continue
            reason = (
                f"Workspace IO blocked: {display_path} is a read-only scientific input. "
                "Write derived artifacts under the run workspace outputs directory."
            )
            return WorkspacePathDecision(
                raw_path=str(raw_path or ""),
                host_path=host_path,
                display_path=display_path,
                relative_path=rel,
                container_path=container,
                guarded=guarded,
                blocked=True,
                reason=reason,
                metadata={
                    "workspace_io_guarded": guarded,
                    "workspace_io_blocked": True,
                    "workspace": workdir.as_posix(),
                    "host_path": host_path.as_posix(),
                    "container_path": container,
                    "read_only_scientific_input": True,
                },
            )

    metadata: dict[str, object] = {
        "workspace_io_guarded": guarded,
        "workspace": workdir.as_posix(),
        "host_path": host_path.as_posix(),
    }
    if rel:
        metadata["relative_path"] = rel
    if container:
        metadata["container_path"] = container

    if guarded and not inside and not full and not _operation_allowed_outside_workspace(operation):
        reason = (
            f"Workspace IO blocked: tool '{tool_id}' cannot {operation} outside "
            f"the active workspace while sandbox mode is enabled. Call import_resource "
            f"for external inputs first, then use the returned /workspace/... path."
        )
        return WorkspacePathDecision(
            raw_path=str(raw_path or ""),
            host_path=host_path,
            display_path=host_path.as_posix(),
            relative_path="",
            container_path="",
            guarded=guarded,
            blocked=True,
            reason=reason,
            metadata={**metadata, "workspace_io_blocked": True},
            needs_approval=desktop_file and getattr(context, "desktop_permissions", None) is not None,
        )

    return WorkspacePathDecision(
        raw_path=str(raw_path or ""),
        host_path=host_path,
        display_path=display_path,
        relative_path=rel,
        container_path=container,
        guarded=guarded,
        metadata=metadata,
        host_access=full,
    )


def _current_goal_write_rules(context: ToolContext) -> dict | None:
    """A write restriction belongs to the active host-issued goal round only."""
    request_id = (getattr(context, "extra", None) or {}).get("request_id")
    if not request_id:
        return None
    for message in reversed(getattr(context, "messages", None) or []):
        if getattr(message, "role", "") != "user":
            continue
        meta = getattr(message, "metadata", None) or {}
        if meta.get("internal") is not True:
            return None
        if meta.get("purpose") in {"turn_budget_boundary", "tool_budget_boundary"}:
            continue
        if (meta.get("purpose") == "goal_continuation" and meta.get("goal_id")
                and meta.get("goal_round_id") == request_id and not meta.get("superseded_by_guidance")):
            return meta
        return None
    return None


async def authorize_workspace_io_path(
    raw_path: str, context: ToolContext, *, tool_id: str, operation: str, arguments: dict | None = None,
) -> WorkspacePathDecision:
    decision = resolve_workspace_io_path(raw_path, context, tool_id=tool_id, operation=operation)
    if operation in {"write", "edit", "delete"} and (not decision.blocked or decision.needs_approval):
        rules = _current_goal_write_rules(context) or {}
        target = rules.get("goal_write_target")
        create_only = rules.get("goal_read_before_create")
        if target or create_only:
            requested = _requested_workspace_relative_path(raw_path, _workdir_from_context(context))
            reason = ""
            if target and (decision.relative_path != target or requested != target):
                reason = "本目标只允许改动指定的输出文件。请勿创建其他文件，记录进度可使用目标检查点。"
            elif operation != "write" and create_only and create_only in (requested, decision.relative_path):
                reason = "本目标要求确认文件不存在后才能新建，不能编辑或删除已有文件。"
            if reason:
                return replace(decision, blocked=True, reason=reason, needs_approval=False,
                               metadata={**decision.metadata, "goal_write_out_of_scope": True, "user_error": reason})
    if not decision.needs_approval:
        return decision
    prompt = (context.extra or {}).get("__permission_prompt__")
    if not callable(prompt):
        return decision
    answer = await prompt(tool_id, {
        "path": str(decision.host_path), "operation": operation, "sandbox_escalation": "external_path",
        **(arguments or {}),
    })
    if approval_allowed(answer):
        return replace(decision, blocked=False, reason="", needs_approval=False, host_access=True,
                       metadata={**decision.metadata, "workspace_io_blocked": False, "desktop_host": True})
    reason = answer.refusal_message() if isinstance(answer, ApprovalReview) else "该文件操作未获批准。请使用权限范围内的文件。"
    return replace(decision, reason=reason, needs_approval=False, metadata={
        **decision.metadata, "permission_denied": True, "execution_skipped": True,
    })


def resolve_desktop_host_cwd(raw_path: str | None, context: ToolContext) -> Path:
    decision = resolve_workspace_io_path(raw_path or ".", context, tool_id="read", operation="read")
    if decision.blocked:
        raise ValueError(decision.reason)
    if decision.host_access:
        return decision.host_path
    return _resolve_host_path(raw_path or ".", _workdir_from_context(context))


def display_path_for_host_path(path: str | Path, context: Optional[ToolContext]) -> str:
    workdir = _workdir_from_context(context)
    host_path = Path(path).expanduser().resolve(strict=False)
    external_container = _external_container_for_host_path(host_path, context)
    if external_container:
        return external_container
    guarded = _guard_enabled(context)
    _, container = _relative_and_container(host_path, workdir)
    if guarded and container:
        return container
    return host_path.as_posix()
