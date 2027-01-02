"""Native resource resolution, installed only by the desktop launcher."""
from __future__ import annotations

import hmac
import hashlib
import asyncio
import base64
import os
import json
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from ..atomic_storage import atomic_write_json, file_transaction
from .auth import require_current_user
from .desktop_permissions import get_mode, live_permission_mode, set_mode
from .state import ServerState
from . import workdirs, project_roots
from .workspace_scope import _workspace_context_from_request, _resolve_user_workdir_path
from ..session.manager import SessionManager


class ProjectFolderSelection(BaseModel):
    path: str = Field(min_length=1)
    identity: list[str] = Field(min_length=2, max_length=2)
    access: Literal['ro', 'rw']


class CreateDesktopProject(BaseModel):
    workspace_id: str = Field(pattern=r'^ws-[a-f0-9]{24}$')
    name: str = Field(min_length=1, max_length=100)
    folders: list[ProjectFolderSelection] = Field(min_length=1)


async def _probe_artifact_service(url: str, service_id: str = '') -> str:
    from .desktop_config import remote_services_paused
    if remote_services_paused():
        return 'unconfigured'
    if not url:
        return "unconfigured"
    try:
        from ..artifact_transport import _artifact_endpoint
        _, configured_url, headers = _artifact_endpoint(service_id)
        if configured_url != url.rstrip('/'):
            return 'disconnected'
        import httpx
        async with httpx.AsyncClient(timeout=5, follow_redirects=False) as client:
            async with client.stream('GET', f"{url.rstrip('/')}/health", headers=headers) as response:
                return "connected" if 200 <= response.status_code < 300 else "disconnected"
    except Exception:
        return "disconnected"


def desktop_router(token: str, *, mobile=None) -> APIRouter:
    from .desktop_drafts import desktop_drafts
    router = APIRouter(prefix="/api/desktop", include_in_schema=False)
    router.add_api_route("/drafts", desktop_drafts, methods=["POST"])
    from .desktop_inference import router as model_router
    from .desktop_files import router as file_router
    from .desktop_git import router as git_router
    router.include_router(model_router)
    router.include_router(file_router)
    router.include_router(git_router)
    from .desktop_compute import router as compute_router
    router.include_router(compute_router)

    @router.post("/projects")
    def open_project(request: Request, payload: dict):
        context = native_scope(request, "")
        runtime = Path(ServerState.get_workdir()).resolve()
        source, info = project_roots.checked_directory(runtime, str(payload.get("path") or ""))
        if "identity" in payload and payload["identity"] != [str(info.st_dev), str(info.st_ino)]:
            raise HTTPException(409, "所选文件夹已变更，请重新选择")
        identity = hashlib.sha256(os.fsencode(source) + f":{info.st_dev}:{info.st_ino}".encode()).hexdigest()[:16]
        name = f"{workdirs.sanitize_workdir_name(source.name)[:40] or 'project'}-{identity}"
        owner = dict(tenant_id=context.tenant_id, user_id=context.user_id)
        target = workdirs.resolve_user_workdir_path(str(runtime), name, **owner)
        # The binding lives outside the project. Purge only sees the managed workspace.
        with workdirs._WORKSPACE_MUTATION_LOCK:
            bound = workdirs.WorkspaceContext(context.tenant_id, context.user_id, name)
            state = workdirs.workspace_state(str(runtime), bound) or {}
            if target.exists() and state.get("status") != "purged":
                if project_roots.inventory(str(runtime), bound) is None:
                    raise HTTPException(409, "工作区名称已占用")
            else:
                workdirs.create_user_workdir(str(runtime), name, **owner)
            project_roots.attach(str(runtime), bound, str(source), "rw", primary=True,
                                 expected_identity=payload.get("identity", [str(info.st_dev),str(info.st_ino)]))
        return {"name": name}

    def native_scope(request, workspace_id):
        if not hmac.compare_digest(request.headers.get("x-tcode-desktop-native", ""), token):
            raise HTTPException(403, "Native desktop access required")
        require_current_user(request)
        context = _workspace_context_from_request(request, workspace_id=workspace_id)
        for field in ("user_id", "tenant_id"):
            expected = request.headers.get("x-tcode-dialog-" + field.replace("_", "-"))
            if expected is not None and expected != getattr(context, field):
                raise HTTPException(409, "账号或租户已切换，操作已取消")
        return context

    @router.post("/resources")
    async def resources(request: Request, payload: dict):
        workspace = payload.get("workspace_id")
        if not isinstance(workspace, str) or not workspace:
            raise HTTPException(422, "请先选择本地项目")
        if not all(request.headers.get("x-tcode-dialog-"+key) for key in ("user-id", "tenant-id")):
            raise HTTPException(403, "请重新确认本机账号")
        context = native_scope(request, workspace)
        workdirs.assert_workspace_active(ServerState.get_workdir(), context)
        directory = _resolve_user_workdir_path(context.workspace_id, context).resolve(strict=True)
        from ..resource_packages import desktop_action
        return await desktop_action(directory, payload)

    if mobile is not None:
        @router.post("/mobile")
        async def phone_access(request: Request, payload: dict):
            context = native_scope(request, "")
            try:
                return await mobile.act(context, payload)
            except HTTPException:
                raise
            except (ValueError, OSError, KeyError, TypeError):
                if payload.get("channel") == "quick":
                    raise HTTPException(400, "无法开启远程访问，请检查连接组件和电脑网络") from None
                raise HTTPException(400, "请核对局域网地址、证书和匹配的 PEM 私钥") from None
            except Exception:
                raise HTTPException(503, "暂时无法连接，请检查移动访问设置") from None

    @router.get("/chat-permissions")
    async def chat_permissions(request: Request, session_id: str):
        context = native_scope(request, "")
        session = await SessionManager.get(session_id, tenant_id=context.tenant_id, user_id=context.user_id)
        if session is None:
            raise HTTPException(404, "会话不存在")
        return {"mode": get_mode(session), "active_mode": live_permission_mode(session.id)}

    @router.put("/chat-permissions")
    async def update_chat_permissions(
        request: Request, session_id: str, mode: Literal["ask", "review", "full"],
    ):
        context = native_scope(request, "")
        session = await SessionManager.get(session_id, tenant_id=context.tenant_id, user_id=context.user_id)
        if session is None or SessionManager.is_archived_session(session):
            raise HTTPException(404, "会话不存在或已归档")
        set_mode(session, mode)
        agent = ServerState.agents.get(session.id)
        permissions = getattr(agent, "desktop_permissions", None)
        if permissions is not None and ServerState.is_running(session.id):
            permissions.change_reviewer(mode)
        return {"mode": mode, "active_mode": live_permission_mode(session.id)}

    @router.get("/sandbox-service")
    async def sandbox_service(
        request: Request, workspace_id: str, session_id: str, process_id: str, port: int, path: str = "/",
    ):
        from ..runtime.sandbox import get_sandbox_runtime
        from ..runtime.sandbox.macos_native import MacOSNativeRuntime
        from ..tools.builtin.process_runtime import ProcessRuntime

        context = native_scope(request, workspace_id)
        if not 1 <= port <= 65535 or not session_id:
            raise HTTPException(400, "无效的沙箱服务地址")
        owner = dict(
            tenant_id=context.tenant_id, user_id=context.user_id,
            workspace_id=context.workspace_id, session_id=session_id,
        )
        process = await ProcessRuntime.get(process_id, owner=owner)
        runtime = get_sandbox_runtime()
        if not isinstance(runtime, MacOSNativeRuntime) or not process:
            raise HTTPException(404, "当前会话没有此沙箱服务")
        try:
            status, content_type, body = await runtime.request_service(process.sandbox_job_id, owner, port, path)
        except (OSError, TimeoutError, ValueError) as exc:
            raise HTTPException(404, str(exc) or "沙箱服务不可用") from exc
        return {"status": status, "content_type": content_type, "body": base64.b64encode(body).decode("ascii")}

    @router.post("/projects/create")
    def create_project(request: Request, payload: CreateDesktopProject):
        context = native_scope(request, payload.workspace_id)
        name = payload.name.strip()
        if not name or any(ord(char) < 32 or ord(char) == 127 for char in name):
            raise HTTPException(400, "请输入有效的工作区名称")
        try:
            return project_roots.create_project(ServerState.get_workdir(), context, name, payload.folders)
        except OSError as exc:
            raise HTTPException(500, "无法创建工作区，请检查本机工作区目录是否可写") from exc

    def project_roots_payload(runtime, context):
        from .project_files import available
        project, display_name = project_roots.inventory_with_display_name(runtime, context)
        if not project:
            raise HTTPException(404, "请先打开一个项目")
        fallback_name = next(
            (Path(row["path"]).name for row in project["roots"] if row["root_id"] == "primary"),
            context.workspace_id.rsplit("-", 1)[0],
        )
        roots = [
            {
                "id": row["root_id"], "path": row["path"], "name": Path(row["path"]).name,
                "access": row["access"], "available": available(row),
            }
            for row in project["roots"]
        ]
        return {**project, "name": display_name or fallback_name, "roots": roots}

    @router.get("/project-roots")
    def get_project_roots(request: Request, workspace_id: str):
        return project_roots_payload(ServerState.get_workdir(), native_scope(request, workspace_id))

    @router.post("/project-roots")
    def add_project_root(request: Request, payload: dict):
        workspace = str(payload.get("workspace_id") or "")
        context = native_scope(request, workspace)
        if not isinstance(payload.get("identity"), list):
            raise HTTPException(400, "缺少所选文件夹身份，请重新选择")
        runtime = ServerState.get_workdir()
        try:
            project_roots.attach(
                runtime, context, str(payload.get("path") or ""), payload.get("access", "ro"),
                expected_identity=payload["identity"], expected_version=(payload.get("generation"), payload.get("revision")),
            )
        except project_roots.ProjectRevisionConflict as exc:
            raise HTTPException(409, "项目已变更，请重新选择文件夹") from exc
        return project_roots_payload(runtime, context)

    @router.patch("/project-roots")
    def change_project_root(request: Request, payload: dict):
        workspace_id = str(payload.get("workspace_id") or "")
        context = native_scope(request, workspace_id)
        runtime = ServerState.get_workdir()
        root_id = str(payload.get("root_id") or "")
        action = payload.get("action")
        expected_version = (payload.get("generation"), payload.get("revision"))
        try:
            if action == "remove":
                project_roots.unlink(runtime, context, root_id, expected_version=expected_version)
            elif action in ("ro","rw","default"):
                project_roots.update(
                    runtime, context, root_id, access=None if action == "default" else action,
                    make_default=action == "default", expected_version=expected_version,
                )
            else:
                raise HTTPException(400, "不支持的目录操作")
        except project_roots.ProjectRevisionConflict as exc:
            raise HTTPException(409, "目录列表已变更，请刷新后重试") from exc
        return project_roots_payload(runtime, context)

    def primary_project_grant(runtime, context):
        project = project_roots.inventory(runtime, context)
        row = next((grant for grant in project["roots"] if grant["root_id"] == "primary"), None) if project else None
        if not row or not row["path"]:
            return None
        source = Path(row["path"])
        try:
            info = source.stat()
        except OSError:
            raise HTTPException(409, "原项目目录不可用，请重新选择")
        if (info.st_dev, info.st_ino) != (row["device"], row["inode"]) or source.resolve() != source:
            raise HTTPException(409, "原项目目录已变更，请重新选择")
        return row

    @router.post("/project-input")
    def snapshot_project_input(request: Request, payload: dict):
        from . import project_files
        workspace_id = str(payload.get("workspace_id") or "")
        context = native_scope(request, workspace_id)
        project = project_roots.inventory(ServerState.get_workdir(), context)
        if not project:
            raise HTTPException(404, "工作区未关联项目")
        if any(project[k] != payload.get(k) for k in ("generation","revision")):
            raise HTTPException(409, "项目已变更，请重新选取文件")
        selected = str(payload.get("path") or "")
        if not Path(selected).is_absolute():
            raise HTTPException(400, "请选择项目内的文件")
        row, relative = project_roots.resolve(project, selected)
        with project_files.opened(row, relative):
            return {"relative_path": f"@roots/{row['root_id']}/{relative}"}

    @router.post('/model-settings')
    async def model_settings_route(request: Request, payload: dict):
        if not hmac.compare_digest(request.headers.get('x-tcode-desktop-native', ''), token):
            raise HTTPException(403, '模型配置只能通过桌面设置修改')
        from .auth_api import _require_tenant_admin
        actor = _require_tenant_admin(request)
        from .desktop_models import model_settings
        return await model_settings(payload, actor=actor)

    @router.get("/services")
    async def service_status(request: Request, retry: bool = False):
        user = require_current_user(request)
        from ..mcp.personal_binding import allows_owner
        from ..mcp.manager_auto import MCPManager
        from ..runtime.workspace_registry import registry_workspace

        state = os.environ.get("TCODE_DESKTOP_REMOTE_STATE", "unconfigured")
        if state == "configured":
            try:
                with registry_workspace(ServerState.get_workdir()):
                    await asyncio.wait_for(MCPManager.initialize(ServerState.get_workdir()), timeout=12)
                    if retry:
                        await asyncio.wait_for(MCPManager.reconnect_server("job-protocol-mcp"), timeout=12)
                    status = (await MCPManager.get_status()).get("job-protocol-mcp")
                    state = "connected" if status and status.status == "connected" else "disconnected"
            except Exception:
                state = "disconnected"
        # Do not expose endpoint credentials or raw network exception strings.
        from .desktop_config import local_development_services, missing_local_targets, remote_url
        source = Path(os.environ.get("TCODE_DESKTOP_MCP_CONFIG", ""))
        try:
            config = json.loads(source.read_text(encoding="utf-8")) if source.is_file() else {}
        except (OSError, ValueError):
            config = {}
        job = config.get("job-protocol-mcp", {}) if isinstance(config, dict) else {}
        managed = bool(os.environ.get("TCODE_INTERNAL_JOB_PROTOCOL_URL"))
        job_url = "" if managed else str(job.get("url") or "")
        try:
            from ..artifact_transport import _artifact_service_url
            artifact_url = _artifact_service_url()
        except (ValueError, RuntimeError):
            artifact_url = ''
        artifact_configured = remote_url(artifact_url, allow_loopback=local_development_services())
        artifact_state = "unconfigured"
        artifacts = []
        try:
            from .artifact_services_api import artifact_service_status
            artifacts = await artifact_service_status()
            artifact_state = next((item['state'] for item in artifacts if item['default']), 'unconfigured')
        except (ValueError, TypeError):
            artifact_state = 'invalid'
        protocol = {"state": state, "url": job_url, "managed": managed}
        if isinstance(config, dict):
            # The desktop lists personal file bindings for both direct and
            # asynchronous MCPs. This counts registrations, not health checks.
            protocol["personal_file_bindings"] = sum(
                1 for name, entry in config.items()
                if not name.startswith("$") and isinstance(entry, dict) and entry.get("enabled", True)
                and entry.get("personal_artifact_id") and allows_owner(entry, user.tenant_id, user.user_id)
            )
        if missing := await asyncio.to_thread(missing_local_targets):
            protocol["missing_local_targets"] = missing
        return {"remote": state, "config_file": os.environ.get("TCODE_DESKTOP_MCP_CONFIG", ""),
                "job_protocol": protocol,
                "artifact": {"state": artifact_state, "url": artifact_url},
                "artifacts": artifacts,
                "artifact_configured": bool(artifacts) or artifact_configured,
                "dev_local_services": local_development_services(),
                "local_execution": "offline-single-process" if os.environ.get("TCODE_DESKTOP_NATIVE_READY") == "1" else "unavailable", "local_runner_required": False}

    @router.get("/services/config")
    async def read_service_config(request: Request):
        from .desktop_config import artifact_configuration
        from .managed_job_protocol import read_config

        user = require_current_user(request)
        try:
            config = read_config(os.environ.get("TCODE_DESKTOP_MCP_CONFIG"))
        except (OSError, ValueError) as exc:
            raise HTTPException(409, "无法读取现有桌面配置") from exc
        job = config.get("job-protocol-mcp", {})
        job = job if isinstance(job, dict) else {}
        desktop_entry = config.get("$desktop", {})
        try:
            artifacts = artifact_configuration(desktop_entry)
        except (ValueError, TypeError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return {
            **artifacts,
            "can_edit": user.role in {"owner", "admin"},
            "job_protocol_url": str(job.get("url") or ""),
            "job_protocol_enabled": job.get("enabled", True) is not False,
            "artifact_service_url": str(desktop_entry.get("artifact_service_url", os.environ.get("TCODE_DESKTOP_ARTIFACT_SERVICE_URL", ""))),
            "transport": str(job.get("transport") or "streamable-http"),
            "restart_required": False,
        }

    @router.put("/services/config")
    async def write_service_config(request: Request):
        from .desktop_config import artifact_configuration, local_development_services, remote_url
        from .managed_job_protocol import read_config

        user = require_current_user(request)
        if user.role not in {"owner", "admin"}:
            raise HTTPException(403, "Tenant admin role is required")
        try:
            payload = await request.json()
        except ValueError as exc:
            raise HTTPException(400, "配置必须是 JSON 对象") from exc
        if not isinstance(payload, dict):
            raise HTTPException(400, "配置必须是 JSON 对象")
        config_path = os.environ.get("TCODE_DESKTOP_MCP_CONFIG")
        if not config_path:
            raise HTTPException(409, "桌面配置文件未初始化")
        source = Path(config_path)
        allow_loopback = local_development_services()
        fields = {"job_protocol_url": "url", "job_protocol_enabled": "enabled", "transport": "transport"}
        job_changes = {field: payload[key] for key, field in fields.items() if key in payload}
        artifact_fields = ("artifact_services", "artifact_default_service_id", "artifact_target_services")
        artifact_changes = {key: payload[key] for key in artifact_fields if key in payload}

        with file_transaction(source):
            try:
                current = read_config(source)
            except (OSError, ValueError) as exc:
                raise HTTPException(409, "无法读取现有桌面配置，未覆盖原文件") from exc
            desktop_entry = current.get("$desktop", {})
            if not isinstance(desktop_entry, dict):
                raise HTTPException(409, "桌面配置格式无效，未覆盖原文件")
            if job_changes:
                existing = current.get("job-protocol-mcp", {})
                if not isinstance(existing, dict):
                    raise HTTPException(409, "Job Protocol 配置格式无效，未覆盖原文件")
                job = {
                    "url": "", "transport": "streamable-http", "enabled": bool(existing.get("url")),
                    "connect_timeout": 10000, "timeout": 300000,
                    **existing, **job_changes,
                }
                job["url"] = str(job["url"] or "").strip()
                if not isinstance(job["enabled"], bool):
                    raise HTTPException(400, "Job Protocol 启用状态必须是布尔值")
                if job["enabled"] and not remote_url(job["url"], allow_loopback=allow_loopback):
                    raise HTTPException(400, "Job Protocol 地址必须是有效的远程 HTTP(S) URL")
                if job["transport"] not in ("streamable-http", "sse"):
                    raise HTTPException(400, "不支持的 MCP transport")
                current["job-protocol-mcp"] = job
                if {"url", "enabled"} & job_changes.keys():
                    desktop_entry["managed_job_protocol"] = False
            if artifact_changes:
                try:
                    if "artifact_services" in artifact_changes and not isinstance(artifact_changes["artifact_services"], dict):
                        raise ValueError("Artifact 服务配置必须是对象")
                    artifacts = artifact_configuration(
                        {**desktop_entry, **artifact_changes},
                        saving="artifact_target_services" in artifact_changes,
                    )
                except (ValueError, TypeError) as exc:
                    raise HTTPException(400, str(exc)) from exc
                default_entry = artifacts["artifact_services"].get(artifacts["artifact_default_service_id"], {})
                desktop_entry.update(artifacts, artifact_service_url=default_entry.get("url", ""))
            elif "artifact_service_url" in payload:
                artifact_url = str(payload["artifact_service_url"] or "").strip()
                if artifact_url and not remote_url(artifact_url, allow_loopback=allow_loopback):
                    raise HTTPException(400, "Artifact 地址必须是有效的远程 HTTP(S) URL")
                desktop_entry["artifact_service_url"] = artifact_url
            current["$desktop"] = desktop_entry
            atomic_write_json(source, current)
        # The launcher owns environment and MCP lifecycle; apply on next restart.
        return {"saved": True, "restart_required": True}

    @router.get("/workspace")
    async def resolve_workspace(request: Request, workspace_id: str):
        # HttpOnly gate cookie alone is insufficient: only the main process
        # knows this extra credential, which is never exposed via preload.
        context = native_scope(request, workspace_id)
        runtime = ServerState.get_workdir()
        workdirs.assert_workspace_active(runtime, context)
        root = _resolve_user_workdir_path(context.workspace_id, context).resolve(strict=True)
        row = primary_project_grant(runtime, context)
        return {"path": row["path"] if row else str(root)}

    @router.get("/file")
    async def resolve_workspace_file(request: Request, workspace_id: str, path: str):
        if not hmac.compare_digest(request.headers.get("x-tcode-desktop-native", ""), token):
            raise HTTPException(403, "Native desktop access required")
        require_current_user(request)
        context = _workspace_context_from_request(request, workspace_id=workspace_id)
        workdirs.assert_workspace_active(ServerState.get_workdir(), context)
        from .files_api import _resolve_workspace_file_path
        from . import project_files
        project = project_roots.inventory(ServerState.get_workdir(), context)
        if project:
            root = _resolve_user_workdir_path(context.workspace_id, context)
            relative = project_roots.managed_input_relative(path, root)
            if relative is not None:
                info = root.stat()
                with project_files.opened({"path": root, "device": info.st_dev, "inode": info.st_ino}, relative):
                    return {"path": str(root / relative)}
        if project_roots.uses_project_root(project, path):
            row, rel = project_roots.resolve(project, path)
            with project_files.opened(row, rel):
                return {"path": str(Path(row["path"]) / rel)}
        _root, target = await asyncio.to_thread(_resolve_workspace_file_path, path, context, desktop_preview=True)
        if not target.is_file() or target.is_symlink():
            raise HTTPException(404, "File not found")
        return {"path": str(target)}

    return router
