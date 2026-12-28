"""Policy owned by the site, separate from the MCP's untrusted declaration."""
from __future__ import annotations

from uuid import uuid4

from fastapi import HTTPException
from pydantic import Field, ValidationError

from ...protocol.inference import Strict, digest
from .catalog import require


class OutputBudget(Strict):
    members: int = Field(ge=1, le=1024)
    bytes: int = Field(ge=1, le=500 * 1024**2)


class ToolPolicy(Strict):
    paused: bool = False
    integrations: bool = False
    output_budget: OutputBudget | None = None


def identities(name, settings):
    """Recover pre-policy IDs from the *saved* manifest. Never renumber surviving tools."""
    tools = settings["declaration"]["tools"]
    prior = settings.get("tool_ids", {})
    require(isinstance(prior, dict) and 0 < len(tools) <= 100)
    require(len({tool["name"] for tool in tools}) == len(tools), 409, "contract_changed")
    ids = dict(prior)
    for tool in tools:
        method = tool["name"]
        if method not in ids:
            ids[method] = name if not ids and len(tools) == 1 else name + "." + digest(method)[7:23]
    require(len(ids) <= 100 and len(set(ids.values())) == len(ids))
    for method, key in ids.items():
        require(key in (name, name + "." + digest(method)[7:23]))
    return ids


def public_settings(row):
    settings = row["site_async"]
    policies = settings.get("policies", {})
    public = {}
    for tool in settings["declaration"]["tools"]:
        method = tool["name"]
        policy = policies.get(method, {})
        public[method] = dict(
            paused=policy.get("paused", False), integrations=bool(policy.get("app_generation")),
            output_budget=policy.get("output_budget"),
            file_output=tool["output"]["contract"] == "artifact-bundle-v1",
        )
    return dict(tool_policies=public, policy_version=digest([row["enabled"], settings]))


def edit_policies(old, payload):
    """Apply a partial edit to a checked manifest. Never accept grants or IDs from the UI."""
    if not old or payload.get("policy_version") != public_settings(old)["policy_version"]:
        raise HTTPException(409, "工具设置已变化，请刷新后重试")
    checked = public_settings(old)["tool_policies"]
    edits = payload.get("tool_policies")
    if not isinstance(edits, dict) or not edits.keys() <= checked.keys():
        raise HTTPException(400, "请选择已登记的工具")
    policies = dict(old["site_async"].get("policies", {}))
    for method, patch in edits.items():
        if not isinstance(patch, dict):
            raise HTTPException(400, "工具设置无效")
        current = {k: v for k, v in checked[method].items() if k != "file_output"}
        try:
            policy = ToolPolicy.model_validate({**current, **patch})
        except ValidationError:
            raise HTTPException(400, "请检查工具设置、文件数量和总大小") from None
        entry = {}
        if policy.paused:
            entry["paused"] = True
        if policy.integrations:
            entry["app_generation"] = policies.get(method, {}).get("app_generation") or uuid4().hex
        if policy.output_budget:
            if not checked[method]["file_output"]:
                raise HTTPException(400, "仅输出文件的工具可设置文件额度")
            entry["output_budget"] = policy.output_budget.model_dump()
        if entry:
            policies[method] = entry
        else:
            policies.pop(method, None)
    return policies
