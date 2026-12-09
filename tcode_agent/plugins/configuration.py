"""Read plugin declarations without importing or starting any plugin code."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any


def safe_plugin_name(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_]+", "_", text).strip("_") or "plugin"


def read_plugin_config(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _plugin_items(value: Any) -> list:
    return value if isinstance(value, list) else []


def _plugin_path(item: dict[str, Any]) -> str:
    return str(item.get("path") or item.get("module") or "").strip()


def _source_root(config_dir: Path, configured_root: Path, items: list[dict], project_root: str) -> Path:
    if config_dir.resolve() != configured_root:
        return config_dir
    if project_root:
        return Path(project_root).expanduser().resolve()
    if configured_root.name == ".tcode-local":
        # Private settings may retain plugin paths relative to the project.
        for item in items:
            path = _plugin_path(item)
            if path and not Path(path).expanduser().is_absolute() and (configured_root.parent / path).exists():
                return configured_root.parent
    return config_dir


def read_plugin_sources(
    workdir: str,
    *,
    config_path: Path | None = None,
    include_unconfigured: bool = False,
) -> dict[str, Any]:
    """Collect the same file and discovery sources for live and frozen selection."""
    from ..config.manager import ConfigManager

    workspace = Path(workdir).resolve()
    configured_root = Path(ConfigManager.resolve_config_root(workdir)).resolve()
    config_paths = ConfigManager.get_config_paths(workdir)
    effective_root = Path(config_paths[-1]).parent if config_paths else configured_root
    paths = [config_path or workspace / ".tcode" / "plugins.json"]
    paths.extend(Path(path).parent / "plugins.json" for path in config_paths)
    paths.append(effective_root / "plugins.json")
    configured = []
    auto_discover = True
    project_root = os.environ.get("TCODE_PROJECT_ROOT", "").strip()
    for path in dict.fromkeys(path.absolute() for path in paths):
        values = read_plugin_config(path)
        auto_discover = bool(values.get("auto_discover", auto_discover))
        items = [item for item in _plugin_items(values.get("plugins")) if isinstance(item, dict)]
        if items:
            root = _source_root(path.parent, configured_root, items, project_root)
            configured.extend({**item, "_source_root": str(root)} for item in items)

    discovered = []
    discovery_root = effective_root / "plugins"
    if (auto_discover or include_unconfigured) and discovery_root.is_dir():
        for child in sorted(discovery_root.iterdir()):
            if child.name.startswith((".", "_")) or not child.is_dir():
                continue
            if (child / "plugin.py").is_file() and (child / "plugin.json").is_file():
                discovered.append({
                    "name": child.name.replace("_", "-"),
                    "path": str(child),
                    "enabled": auto_discover,
                    "source": "auto_discover",
                    "_source_root": str(workspace),
                })
    return {
        "schema_version": 2,
        "config_root": str(effective_root if config_paths else workspace),
        "auto_discover": auto_discover,
        "configured": configured,
        "discovered": discovered,
    }


def select_plugins(workdir: str, config: dict[str, Any], sources: dict[str, Any]) -> list[dict[str, Any]]:
    """Select the first declaration of each plugin, keeping v1 snapshot order."""
    configured = _plugin_items(sources.get("configured"))
    discovered = _plugin_items(sources.get("discovered"))
    declaration_root = str(sources.get("config_root") or workdir)
    declarations = [
        {"source": "tcode.json:plugins", **item, "_source_root": declaration_root}
        for item in _plugin_items(config.get("plugins")) if isinstance(item, dict)
    ]
    declarations.extend({
        "name": safe_plugin_name(Path(path).stem or path),
        "path": path,
        "source": "tcode.json:plugin",
        "_source_root": declaration_root,
    } for path in _plugin_items(config.get("plugin")) if isinstance(path, str))
    if sources.get("schema_version") == 1:
        ordered = [*configured, *discovered, *declarations]
    else:
        ordered = [*configured, *declarations, *discovered]

    selected: dict[str, dict[str, Any]] = {}
    for item in ordered:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        path = _plugin_path(item)
        if not name and path:
            name = Path(path).stem if path.endswith(".py") else Path(path).name or path
        if not name or name.lower() in selected:
            continue
        selected[name.lower()] = {
            "name": name,
            "path": path,
            "enabled": bool(item.get("enabled", True)),
            "config": dict(item.get("config") or {}),
            "permissions": dict(item.get("permissions") or {}),
            "panel_grants": list(item.get("panel_grants") or []),
            "source": str(item.get("source") or "config"),
            "_source_root": str(item.get("_source_root") or workdir),
        }
    return list(selected.values())
