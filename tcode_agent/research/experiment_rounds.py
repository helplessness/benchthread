"""Local experiment rounds using the selected tool's existing Job Protocol contract."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path

from .experiment_runs import experiment_for, owner_for, source_arguments


UNAVAILABLE = "当前工具或参数声明不可用。历史记录仍可查阅，本次未提交，不会自动重试。"
CHANGED = "实验、来源、输入或工具版本已变化，请核对后重新申请审批。未提交计算。"
INVALID = "请核对工具当前允许的参数和输入。未提交计算。"


def _digest(value):
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def contract_id(payload):
    """Compact validation and full inspection must identify the same tool revision."""
    return _digest([payload.get(k) for k in (
        "target_server", "target_tool", "target_version", "schema_hash", "files_hash",
        "binding_fingerprint", "literal_arguments", "parameter_sources",
    )])


async def _describe(context, server, tool):
    from ..mcp._proxy import _extract_contract_payload
    from ..mcp._utils import _context_workspace_claims
    from ..mcp.manager_auto import MCPManager
    from ..mcp.personal_binding import async_entry
    from ..workspace.input_resources import PUBLISHED_INPUT_TARGETS, pin_input_file_contract

    try:
        personal = async_entry(server)
        import os
        from ..mcp.custom_targets import registered_target
        claims = (_context_workspace_claims(context) if personal or registered_target(context, server, tool)
                  or os.environ.get("TCODE_INTERNAL_JOB_PROTOCOL_URL") else {})
        async with asyncio.timeout(10):
            if not MCPManager.is_initialized():
                await MCPManager.initialize()
            result = await MCPManager.call_tool("job-protocol-mcp", "describe_target_tool", {"input": {
                "target_server": server, "target_tool": tool, "detail": "full", **claims,
                **({"issuer": "tcode", "subject": claims["user_id"]} if claims else {}),
            }})
        payload = _extract_contract_payload(result)
        if (payload.get("ok") is not True or not payload.get("schema_hash")
                or (payload.get("target_server", server), payload.get("target_tool", tool)) != (server, tool)
                or not isinstance(payload["input_schema"]["properties"], dict)
                or not isinstance(payload.get("parameter_sources", {}), dict)):
            raise ValueError
        if personal or (server, tool) in PUBLISHED_INPUT_TARGETS or "files" in payload or "files_hash" in payload:
            pinned = pin_input_file_contract(context, server, tool, payload)
            if any(pinned.get(key) != payload.get(key) for key in ("schema_hash", "files_hash", "binding_fingerprint")):
                raise ValueError
        return payload
    except Exception:
        # Neither a failed lookup nor a stale declaration authorizes a fallback.
        raise ValueError(UNAVAILABLE) from None


@dataclass(frozen=True)
class Binding:
    target: tuple[str, str]
    contract: str
    experiment_id: str
    source_id: str
    supplied: tuple[str, ...]
    revision: str

    def review(self):
        return {"research_experiment_id": self.experiment_id, "source_protein_run_id": self.source_id,
                "supplied": list(self.supplied), "revision": self.revision}

    def manifest(self, context, server, tool):
        if self.target != (server, tool):
            raise ValueError(CHANGED)
        experiment_for(context, self.experiment_id)
        return {"research_experiment_id": self.experiment_id, "source_protein_run_id": self.source_id,
                "research_round_revision": self.revision, "research_target_revision": self.contract}


def _reviewable_field(spec):
    # The unit of inheritance and replacement is the whole top-level value.
    # An object/array with mixed ownership cannot safely be copied as a unit.
    # Job Protocol uses inline schemas. Never resolve external references here.
    if isinstance(spec, list):
        return all(_reviewable_field(item) for item in spec)
    if not isinstance(spec, dict):
        return True
    if (spec.get("readOnly") is True or spec.get("writeOnly") is True
            or spec.get("x-tmcp-source", "agent") != "agent"
            or spec.keys() & {"$ref", "$dynamicRef", "$recursiveRef"}):
        return False
    for key, child in spec.items():
        if key in {"properties", "patternProperties", "dependentSchemas", "$defs", "definitions"}:
            if not isinstance(child, dict) or not all(_reviewable_field(item) for item in child.values()):
                return False
        elif key not in {"default", "examples", "const", "enum"} and not _reviewable_field(child):
            return False
    return True


def _merge(contract, old, supplied, *, derive):
    from ..server.compute.catalog import is_business_field
    from ..workspace.protein_run import _redact_sensitive

    # Only named, agent-owned business fields participate. A top-level value
    # (including an object/list) is replaced as a whole, without recursive merges.
    sources = contract.get("parameter_sources", {})
    fields = contract["input_schema"]["properties"]
    allowed = {name for name, spec in fields.items() if is_business_field(name, spec)
               and sources.get(name, "agent") == "agent" and isinstance(spec, dict)
               and _reviewable_field(spec)}
    if not supplied.keys() <= allowed:
        raise ValueError(INVALID)
    values = {key: value for key, value in old.items() if key in allowed and key not in supplied}
    values.update(supplied)
    if _redact_sensitive(values) != values or "[REDACTED]" in json.dumps(values):
        raise ValueError("不能沿用已脱敏的参数，请在连接配置中确认授权。")
    if derive and not any(k not in old or _digest(old[k]) != _digest(v) for k, v in supplied.items()):
        raise ValueError("请选择需要变更的参数或输入，未提交重复运行。")
    return values


def _files(context, target, args, previous):
    from .versions import record_file
    from ..workspace.async_protein_run import resolve_context_input_path
    from ..workspace.input_resources import declared_resource_paths

    # An arbitrary JSON string that looks like a path grants no file access.
    root = Path(owner_for(context)["workdir"])
    paths = declared_resource_paths(*target, args, context=context) or {}
    versions = []
    for parts, kind in paths.items():
        value, old = args, previous
        for part in parts:
            value = value[part]
            try:
                old = old[part]
            except (KeyError, IndexError, TypeError):
                old = None
        if value.lstrip().startswith(("{'kind': 'artifact'", "{'kind': 'artifact_bundle'")):
            raise ValueError("旧记录仅有文本格式的上传引用，请重新选择该文件。")
        path = resolve_context_input_path(context, value)
        if (not path or not path.is_relative_to(root) or (kind == "file" and not path.is_file())
                or (kind == "directory" and not path.is_dir())):
            raise ValueError("请选择当前工作区中的可用输入。")
        # A historical upload may have only a handle (stringified by older
        # writers). Never evaluate it or treat it as a local filename.
        if isinstance(old, str) and old != value and not old.lstrip().startswith(("{", "[")):
            origin = resolve_context_input_path(context, old)
            if origin and path.samefile(origin):
                raise ValueError("同一文件的路径别名不构成变更。")
        if path.is_file():
            versions.append(record_file(root, path))
        elif path.is_dir():
            from ..mcp.artifact_boundary import _directory_entries
            versions.extend(record_file(root, child) for child in _directory_entries(path))
    return sorted(versions, key=lambda item: item["relative_path"])


async def prepare(context, target, experiment_id, source_id, args, *, approved=None):
    """Build or reconstruct a preview. Never dispatch a job or load a private plugin."""
    from ..mcp.custom_targets import authorize_inputs, registered_target
    from ..mcp._utils import _normalize_routed_tool_args, _context_workspace_claims
    from ..session.manager import SessionManager

    if not (isinstance(experiment_id, str) and 0 < len(experiment_id) <= 160
            and isinstance(source_id, str) and len(source_id) <= 128
            and all(v == v.strip() for v in (experiment_id, source_id))):
        raise ValueError(INVALID)
    owner = owner_for(context)
    claims = _context_workspace_claims(context)
    if any(owner[k] != v for k, v in claims.items()):
        raise ValueError(CHANGED)
    experiment = await asyncio.to_thread(experiment_for, context, experiment_id)
    session = await SessionManager.get(context.session_id, **claims, reject_foreign=True)
    project = (getattr(session, "metadata", None) or {}).get("research_id")
    if (not session or Path(session.workdir).resolve() != Path(owner["workdir"])
            or project and project != experiment.research_id):
        raise ValueError("请在原会话所属的工作区和课题中申请实验计算。")
    old, attempt_id, original = {}, "", None
    if source_id:
        old, attempt_id, original = await asyncio.to_thread(
            source_arguments, context, experiment_id, source_id, target)
    contract = await _describe(context, *target)
    identity = contract_id(contract)
    if original is not None and original != identity:
        raise ValueError(CHANGED)
    literal = contract.get("literal_arguments") is True or bool(registered_target(context, *target))

    def fields(values):
        # Only unwrap an old envelope if the current schema does not own that field.
        if (not literal and "input_config" not in contract["input_schema"]["properties"]
                and set(values) == {"input_config"} and isinstance(values["input_config"], dict)):
            return values["input_config"]
        return values

    supplied = fields(args)
    if approved is not None:
        keys = approved.get("supplied")
        if not isinstance(keys, list) or not all(isinstance(k, str) and k in supplied for k in keys):
            raise ValueError(CHANGED)
        supplied = {k: supplied[k] for k in keys}
    def routed(values):
        return values if literal else _normalize_routed_tool_args(values, *target)

    previous = fields(old)
    values = _merge(contract, previous, supplied, derive=bool(source_id))
    expanded = routed(values)
    if approved is None and not await authorize_inputs(context, *target, expanded):
        raise ValueError("未获准读取输入文件，未上传或提交计算。")
    if approved is not None:
        from ..mcp.custom_targets import restore_read_bindings
        from ..workspace.input_resources import declared_resource_paths
        if (reads := getattr(context, "_approved_reads", None)) is not None:
            restore_read_bindings(context, *target, expanded, reads.get("grants"), reads.get("bindings"))
        if (declared_resource_paths(*target, expanded, context=context)
                and getattr(context, "_read_target", None) != target):
            raise ValueError(CHANGED)
    # File pointers address the routed payload. Align old v1 envelopes with
    # the current input shape before checking whether a path is only an alias.
    versions = await asyncio.to_thread(_files, context, target, expanded, routed(previous))
    root = Path(owner["workdir"])
    context._approved_file_hashes = {root / item["relative_path"]: item["sha256"] for item in versions}
    revision = _digest([owner, context.session_id, experiment.research_id, experiment_id, source_id,
                        attempt_id, old, target, identity, contract["input_schema"], sorted(supplied), expanded, versions])
    binding = Binding(target, identity, experiment_id, source_id, tuple(sorted(supplied)), revision)
    if approved is not None and (binding.review() != approved or _digest(expanded) != _digest(args)):
        raise ValueError(CHANGED)
    context._experiment_run = binding
    return expanded


def is_round_review(data):
    decision = data.get("review_decision")
    return ("experiment_run" in data or "boltz_research" in data or data.get("trigger") == "experiment_run"
            or isinstance(decision, dict) and decision.get("trigger") == "experiment_run")


async def restore_review(context, server, tool, args, data):
    if "boltz_research" in data:
        raise ValueError("旧版实验审批仅供查阅，请核对原回执后重新申请审批。未提交计算。")
    saved = data.get("experiment_run")
    if not isinstance(saved, dict):
        raise ValueError(CHANGED)
    await prepare(context, (server, tool), saved.get("research_experiment_id"),
                  saved.get("source_protein_run_id"), args, approved=saved)
