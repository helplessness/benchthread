"""Installed fixed-team contracts. Runtime plugins continue to register in TeamCatalog."""
from __future__ import annotations

import json
from typing import Any

from ..plugins.packaged import LEGACY_WORKFLOWS, contributions, package_file


HISTORICAL_PREFIXES = LEGACY_WORKFLOWS["team_sessions"]
WORKER_PARENT_LENGTH = 12


def worker_session_prefixes(team) -> tuple[str, ...]:
    """Canonical prefixes for the fixed slots created by the host."""
    declared = tuple(str(prefix).strip().strip("-") for prefix in team.session_prefixes)
    prefixes = tuple(prefix for prefix in declared if prefix)
    if prefixes or not team.workers:
        return prefixes
    return (str(team.slug or team.key or "team").strip().strip("-") or "team",)


def fixed_teams():
    for source, entry in contributions("fixed_team"):
        config = json.loads(package_file(source, "team.json").read_bytes())
        if entry["runtime_agent"] != config.get("team_key"):
            raise ValueError("Team runtime mismatch")
        yield source, entry, config


def fixed_config(team) -> dict:
    for source, entry, config in fixed_teams():
        if (getattr(team, "source", "") == "package:" + source
                and entry["key"] == team.key and team.runtime_agent == entry["runtime_agent"]):
            return config
    return {}


def get_peer_policy(team) -> dict[str, Any]:
    cfg = fixed_config(team)
    policy = cfg.get("peer_communication")
    if not isinstance(policy, dict):
        policy = {}
    allowed_reasons = [
        str(item).strip()
        for item in (policy.get("allowed_reasons") or [])
        if str(item).strip()
    ]
    if not allowed_reasons:
        allowed_reasons = ["missing_fact", "need_review", "conflict_check"]
    try:
        max_messages = int(policy.get("max_messages_per_pair_per_session", 3) or 3)
    except Exception:
        max_messages = 3
    try:
        timeout_seconds = int(policy.get("round_timeout_seconds", 180) or 180)
    except Exception:
        timeout_seconds = 180
    return {
        "enabled_default": bool(policy.get("enabled_default", False)),
        "allowed_reasons": allowed_reasons,
        "max_messages_per_pair_per_session": max(1, min(12, max_messages)),
        "round_timeout_seconds": max(30, min(3600, timeout_seconds)),
    }
