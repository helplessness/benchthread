"""Build the repository's static Plugin SDK evidence snapshot."""

from __future__ import annotations

import ast
import json
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from tcode_agent import plugin_sdk
from tcode_agent.plugin_sdk.protocol import WORKER_PROTOCOL
from tcode_agent.plugin_sdk.testing import _private_runtime_modules
from tcode_agent.runtime.plugin_admission import official_plugin_directories


REFERENCE_TARGET = 1
REQUIRED_SURFACES = ("config", "events", "logger", "memory", "provider", "prompt", "tools", "workflows")
PUBLIC_SURFACES = (*REQUIRED_SURFACES, "embeddings", "process", "workspace")
PUBLIC_SDK = "tcode_agent.plugin_sdk"


def _entry_evidence(entry: Path, document: dict[str, Any], contributions: list[str]) -> tuple[list[str], list[str]]:
    used = set(contributions).intersection(PUBLIC_SURFACES)
    if document.get("configSchema"):
        used.add("config")
    if document.get("workflows"):
        used.add("workflows")
    tree = ast.parse(entry.read_text(encoding="utf-8"), filename=str(entry))
    private_imports: set[tuple[int, str]] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in PUBLIC_SURFACES:
            used.add(node.attr)
        if isinstance(node, ast.ImportFrom) and node.module == PUBLIC_SDK:
            if any(alias.name.startswith("Provider") for alias in node.names):
                used.add("provider")
        private_imports.update((node.lineno, module) for module in _private_runtime_modules(node))
    return sorted(used), [f"line {line}: {name}" for line, name in sorted(private_imports)]


def _scan_package(package: Path, root: Path) -> dict[str, Any]:
    manifest = package / "plugin.json"
    name = package.name
    entry = None
    contributions = []
    surfaces = []
    private_imports = []
    errors = []
    try:
        document = json.loads(manifest.read_text(encoding="utf-8"))
        if not isinstance(document, dict):
            raise ValueError("expected a JSON object")
        name = str(document.get("name") or name)
        raw_contributions = document.get("contributes", [])
        if not isinstance(raw_contributions, list):
            raise ValueError("expected a contributions list")
        contributions = sorted({value.strip() for value in raw_contributions if isinstance(value, str) and value.strip()})
        entry_name = str(document.get("entry") or "").partition(":")[0].strip()
        if not entry_name:
            errors.append("entry:file-not-found")
        else:
            target = (package / entry_name).resolve()
            if not target.is_relative_to(package.resolve()):
                errors.append("entry:path-escapes-package")
            elif not target.is_file():
                errors.append("entry:file-not-found")
            else:
                entry = target.relative_to(root)
                surfaces, private_imports = _entry_evidence(target, document, contributions)
    except (OSError, ValueError, SyntaxError, RuntimeError) as exc:
        source = "entry" if entry is not None else "plugin.json"
        errors.append(f"{source}:{type(exc).__name__}")
    public_only = not errors and not private_imports
    return {
        "name": name,
        "manifest": manifest.relative_to(root).as_posix(),
        "entry": entry.as_posix() if entry is not None else "",
        "declared_contributions": contributions,
        "used_public_surfaces": surfaces,
        "private_runtime_imports": private_imports,
        "package_errors": errors,
        "public_sdk_only": public_only,
        "reference_qualified": public_only and bool(contributions),
    }


def _scan_official_plugins(root: Path) -> list[dict[str, Any]]:
    plugins = root / "plugins"
    if plugins.is_symlink():
        return []
    packages = [plugins / directory for directory in sorted(official_plugin_directories())]
    return [
        _scan_package(package, root) for package in packages
        if not package.is_symlink()
        and not (package / "plugin.json").is_symlink() and (package / "plugin.json").is_file()
    ]


@dataclass(frozen=True, slots=True)
class ReadinessGate:
    id: str
    title: str
    summary: str
    evidence: tuple[str, ...]
    required_for_freeze: bool = True
    status: str = "partial"
    blockers: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["evidence"] = list(self.evidence)
        payload["blockers"] = list(self.blockers)
        return payload


SOURCE_GATES = (
    ReadinessGate(
        "single_track_runtime", "Tool、Prompt、Event 生产接入",
        "源码中有宿主准入和三个消费入口，完整端到端覆盖仍待验证。",
        ("tcode_agent/runtime/plugin_admission.py", "tcode_agent/runtime/tool_pipeline.py",
         "tcode_agent/prompt/pipeline.py", "tcode_agent/plugins/hooks.py", "scripts/dshlib/smoke.py"),
    ),
    ReadinessGate(
        "contract_test_and_doctor", "Contract Test 与 Plugin Doctor",
        "公开 CLI 提供 validate、test 和 doctor，并附独立插件夹具。",
        ("tcode_agent/plugin_sdk/cli.py", "tcode_agent/plugin_sdk/testing.py",
         "plugins/third_party_fixtures/community_smoke_plugin/test_contract.py"),
        status="pass",
    ),
    ReadinessGate(
        "job_owner_cursor", "Job Owner、Cursor 与取消结算",
        "任务所有权、取消路径和 Provider 的完整 Cursor 与结算契约仍待核对。",
        ("tcode_agent/runtime/jobs.py", "tcode_agent/server/job_runtime_api.py"),
        required_for_freeze=False,
    ),
    ReadinessGate(
        "lifecycle_ownership", "生命周期、事务与精确所有权",
        "有实例 Scope、事务和面板撤销测试，仍需核对插件加载失败时全部注册项的回滚。",
        ("tcode_agent/runtime/effects.py", "tcode_agent/plugins/manager.py", "tests/test_plugin_panels.py"),
    ),
    ReadinessGate(
        "manifest_context_boundary", "Manifest、Context 与权限边界",
        "有 Manifest v2 校验和面板准入测试，完整 Context 权限覆盖仍待验证。",
        ("tcode_agent/plugin_sdk/schema/plugin-manifest-v2.schema.json",
         "tcode_agent/plugins/context.py", "tests/test_plugin_panels.py"),
    ),
    ReadinessGate(
        "prompt_production_contract", "Prompt 生产契约",
        "有 Prompt 贡献注册和组装实现，贡献排序与完整预算边界仍待回归。",
        ("tcode_agent/prompt/registry.py", "tcode_agent/prompt/pipeline.py", "tcode_agent/harness/prompt_builder.py"),
    ),
    ReadinessGate(
        "provider_compatibility_matrix", "Provider 兼容与暴露矩阵",
        "公开 DTO 与宿主内部 Provider 分别声明，完整兼容与授权矩阵仍待回归。",
        ("tcode_agent/plugins/contracts/plugin_api_v1.json", "tcode_agent/runtime/provider_api.py",
         "tcode_agent/plugins/contracts/provider_api_internal_v1.json"),
    ),
    ReadinessGate(
        "public_api_stability", "公共 API 稳定性",
        "公开导出及 Context 成员可从当前定义生成，签名的长期兼容性仍待验证。",
        ("tcode_agent/plugin_sdk/__init__.py", "tcode_agent/plugin_sdk/contracts.py",
         "tcode_agent/plugins/contracts/plugin_api_v1.json"),
    ),
    ReadinessGate(
        "release_support_policy", "发行、支持与弃用政策",
        "贡献指南规定 SDK 1.x 版本、公开签名变更与弃用期限。",
        ("CONTRIBUTING.md",),
        status="pass",
    ),
    ReadinessGate(
        "session_event_projection", "Session Event 与 Projection",
        "有事件与 SQLite 投影实现，完整回放、恢复和 Compaction 验收仍待核对。",
        ("tcode_agent/session/events.py", "tcode_agent/session/store_sqlite.py"),
        required_for_freeze=False,
    ),
    ReadinessGate(
        "telemetry_redaction_backpressure", "Telemetry 脱敏与反压",
        "有脱敏和队列实现，出口覆盖和高负载行为仍待验证。",
        ("tcode_agent/runtime/telemetry.py", "tcode_agent/plugins/contracts/provider_api_internal_v1.json"),
        required_for_freeze=False,
    ),
    ReadinessGate(
        "tool_pipeline_single_track", "Tool Definition 与执行流水线",
        "有统一执行管线与参数校验实现，所有插件工具分支的实际调用仍待核对。",
        ("tcode_agent/runtime/tool_pipeline.py", "tcode_agent/runtime/tool_arguments.py",
         "tcode_agent/harness/tool_executor.py", "tcode_agent/plugins/contributions.py"),
    ),
    ReadinessGate(
        "trusted_release_scope", "Trusted 首发范围",
        "源码限定官方目录及宿主精确授权，部署场景的信任边界仍待验收。",
        ("tcode_agent/runtime/plugin_admission.py", "tcode_agent/plugins/contracts/plugin_api_v1.json"),
    ),
    ReadinessGate(
        "community_registry_supply_chain", "社区注册表与供应链",
        "有包摘要、签名和审核实现，真实注册表发布与撤销仍待验收。",
        ("tcode_agent/plugin_sdk/community.py", "tcode_agent/plugin_sdk/package.py"),
    ),
    ReadinessGate(
        "isolated_community_worker", "未知社区插件隔离 Worker",
        "有 Worker 及宿主能力代理，目标平台的隔离行为需要各自验收。",
        ("tcode_agent/plugins/isolation.py", "tcode_agent/plugins/capability_broker.py",
         "tcode_agent/plugin_sdk/worker.py", "deploy/plugin-runtime/Dockerfile"),
    ),
    ReadinessGate(
        "stable_release_observation", "发布后的稳定性观察",
        "本报告记录仓库证据，线上稳定性需由发布观察记录验证。",
        (),
        required_for_freeze=False,
        status="not-started",
    ),
)


def plugin_sdk_v1_readiness_document(root: Path) -> dict[str, Any]:
    root = root.resolve()
    scanned = _scan_official_plugins(root)
    qualified = [item for item in scanned if item["reference_qualified"]]
    coverage = {surface: sum(surface in item["used_public_surfaces"] for item in qualified) for surface in sorted(PUBLIC_SURFACES)}
    deficits = {surface: REFERENCE_TARGET - coverage[surface] for surface in REQUIRED_SURFACES if coverage[surface] < REFERENCE_TARGET}
    blockers = [
        *([f"参考插件不足 {REFERENCE_TARGET} 个"] if len(qualified) < REFERENCE_TARGET else []),
        *[f"{surface} 缺 {count} 个参考" for surface, count in deficits.items()],
    ]
    reference_gate = ReadinessGate(
        "official_reference_coverage", "官方公共 SDK 参考插件覆盖",
        f"静态扫描找到 {len(qualified)} 个仅使用公共 SDK 且声明贡献的官方插件。",
        tuple(item["manifest"] for item in qualified),
        status="blocked" if blockers else "pass", blockers=tuple(blockers),
    )
    gates = sorted((*SOURCE_GATES, reference_gate), key=lambda item: item.id)
    required_blockers = [gate.id for gate in gates if gate.required_for_freeze and gate.status != "pass"]
    counts = Counter(gate.status for gate in gates)
    return {
        "schema_version": 1,
        "contract_id": "tcode.plugin-sdk-v1.readiness",
        "audit_scope": "repository-static-readiness",
        "ready_to_freeze_v1": not required_blockers,
        "decision": "v1-freeze-not-verified" if required_blockers else "freeze-v1",
        "status": "blocked" if required_blockers else "pass",
        "release_scope": "official-or-explicit-trusted-host;unknown-isolated-worker",
        "unknown_community_plugin_policy": "isolated-worker-explicit-capability-grants",
        "worker_protocol": WORKER_PROTOCOL,
        "targets": {
            "official_reference_plugins": REFERENCE_TARGET,
            "references_per_frozen_interface": REFERENCE_TARGET,
            "public_surfaces": sorted(PUBLIC_SURFACES),
        },
        "reference_plugins": {
            "scanned_count": len(scanned),
            "qualified_count": len(qualified),
            "qualified_names": [item["name"] for item in qualified],
            "surface_coverage": coverage,
            "surface_deficits": deficits,
            "packages": scanned,
        },
        "summary": {
            "gate_count": len(gates),
            "pass": counts["pass"],
            "partial": counts["partial"],
            "blocked": counts["blocked"],
            "not_started": counts["not-started"],
            "required_blocker_count": len(required_blockers),
        },
        "required_blockers": required_blockers,
        "gates": [gate.to_dict() for gate in gates],
    }


def plugin_sdk_public_contract(path: Path, readiness: dict[str, Any]) -> dict[str, Any]:
    """Keep curated contract policy and derive fields already declared in the SDK."""
    try:
        contract = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"{path.name} 不是有效的 UTF-8 JSON，请核对版本库中的契约源文件") from exc
    if not isinstance(contract, dict) or not all(
        isinstance(contract.get(key), dict) for key in ("manifest", "public_context")
    ):
        raise ValueError(f"{path.name} 缺少有效的 manifest 或 public_context，请核对版本库中的契约源文件")
    contract.update(
        api_version=plugin_sdk.PLUGIN_API_VERSION,
        sdk_version=plugin_sdk.PLUGIN_SDK_VERSION,
        compatibility=plugin_sdk.PLUGIN_SDK_COMPATIBILITY,
        public_exports=list(plugin_sdk.__all__),
        official_public_sdk_references=readiness["reference_plugins"]["qualified_names"],
    )
    contract["manifest"]["api_version"] = plugin_sdk.PLUGIN_API_VERSION
    contract["public_context"]["members"] = sorted(plugin_sdk.PluginContext.__annotations__)
    return contract
