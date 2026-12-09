"""Read and write workspace configuration using ConfigManager path precedence."""

import json
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Optional

from fastapi import HTTPException

from ..atomic_storage import atomic_write_json, file_transaction
from ..config.manager import ConfigManager
from .state import ServerState


def _tcode_config_path_for_workdir(workdir: str, prefer_local: bool = False) -> Path:
    normalized = str(workdir or ServerState.get_workdir()).strip() or ServerState.get_workdir()
    if prefer_local:
        return Path(ConfigManager.get_local_config_path(normalized))
    return Path(ConfigManager.get_config_root_file_path("tcode.json", normalized, prefer_effective=False))


def _agent_mcp_config_path() -> Optional[Path]:
    primary = Path(
        ConfigManager.get_config_root_file_path(
            "mcp_agent_config.json",
            ServerState.get_workdir(),
            prefer_effective=True,
        )
    )
    if primary.exists():
        return primary

    return None


def _load_tcode_config(workdir: Optional[str] = None) -> dict[str, Any]:
    target_workdir = str(workdir or ServerState.get_workdir()).strip() or ServerState.get_workdir()
    ConfigManager.reload(target_workdir)
    data = ConfigManager.get_config_copy()
    return data if isinstance(data, dict) else {}


@contextmanager
def _edit_tcode_config(workdir: str, *, prefer_local: bool):
    """Edit one on-disk configuration under the same lock as its atomic save."""
    path = _tcode_config_path_for_workdir(workdir, prefer_local)
    if path.is_symlink() or path.with_name(path.name + ".lock").is_symlink():
        raise HTTPException(409, "工作区配置文件路径无效")
    with file_transaction(path):
        try:
            config = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            config = {}
        except (OSError, ValueError) as exc:
            raise HTTPException(409, "无法读取现有工作区配置，未覆盖原文件") from exc
        if not isinstance(config, dict):
            raise HTTPException(409, "工作区配置格式无效，未覆盖原文件")
        yield config
        atomic_write_json(path, config)


def _load_agent_mcp_config() -> dict[str, Any]:
    config_path = _agent_mcp_config_path()
    if config_path is None:
        return {}

    try:
        with open(config_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {}
        return data
    except Exception:
        return {}
