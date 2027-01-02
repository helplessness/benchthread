"""Read the same deployment files without evaluating shell commands."""

from __future__ import annotations

import os
import signal
import subprocess
import time
from pathlib import Path

from ..runtime.env_file import load_env_file
from .paths import Blocked
from .runtime import child_options, current


def environment(project: Path, *, desktop: bool = False) -> None:
    env = os.environ
    if desktop and env.get("TCODE_DESKTOP_TEST_INSTANCE") == "1":
        return
    selected = (env.get("TCODE_DESKTOP_ENV_FILE") if desktop else None
                ) or env.get("TCODE_ENV_FILE") or env.get("TCODE_SANDBOX_RUNNER_ENV_FILE")
    if selected == os.devnull:
        return
    if selected:
        path = project / Path(selected).expanduser()
        if not path.is_file() and path.parent == project / "config" and path.name in (
            "local.env", "mcp_host.env", "symphony_route.env",
        ):
            path = project / ".tcode-local" / path.name
    else:
        candidates = ([".tcode-local/desktop.env", "desktop.env"] if desktop else []) + [
            ".tcode-local/local.env", "config/sandbox_production.env",
        ]
        path = next((project / p for p in candidates if (project / p).is_file()), None)
    if desktop and path is None:
        return
    if path is None or not path.is_file():
        raise Blocked("deployment_configuration_missing")
    env["TCODE_ENV_FILE"] = str(path.resolve())
    if desktop:
        # Never merge a Web deployment's credentials, service paths or
        # bootstrap identity into the desktop process or its descendants.
        data = dict(env)
        load_env_file(data, path, protected_keys=set(env))
        public = {
            "TCODE_CONTEXT_COMPACTION_ENABLED", "TCODE_LEGACY_SESSION_COMPACTION", "TCODE_COMPACTION_AUTO",
            "TCODE_COMPACTION_MODEL_CONTEXT_LIMIT", "TCODE_OPENAI_MAX_INPUT_CHARS",
            "TCODE_COMPACTION_RESERVED_TOKENS", "TCODE_COMPACTION_BUFFER_TOKENS",
            "TCODE_COMPACTION_PRUNE", "TCODE_COMPACTION_PRUNE_MINIMUM_TOKENS", "TCODE_COMPACTION_PRUNE_PROTECT_TOKENS",
            "TCODE_COMPACTION_PROTECTED_TOOLS", "TCODE_COMPACTION_SUMMARY_CONTEXT_TOKENS",
            "TCODE_COMPACTION_SUMMARY_PER_MESSAGE_TOKENS", "TCODE_COMPACTION_RECENT_KEEP_MESSAGES",
            "TCODE_COMPACTION_RECENT_MESSAGE_TOKENS",
            "TCODE_OUTCOME_GUARD", "TCODE_OUTCOME_INTENT_PLANNER_ENABLED", "TCODE_OUTCOME_PLANNER_TIMEOUT_SECONDS",
            "TCODE_OUTCOME_VALIDATOR_TIMEOUT_SECONDS", "TCODE_DETERMINISTIC_VERIFIER_ENABLED", "TCODE_EXPOSE_OUTCOME_VALIDATION",
            "TCODE_MODEL_CONTEXT_ASSEMBLY", "TCODE_MODEL_CONTEXT_ACTIVATION_TOKENS", "TCODE_MODEL_CONTEXT_TARGET_TOKENS",
            "TCODE_MODEL_CONTEXT_RECENT_TURNS", "TCODE_MODEL_CONTEXT_USER_CHARS", "TCODE_MODEL_CONTEXT_ASSISTANT_CHARS",
            "TCODE_MODEL_CONTEXT_TOOL_CHARS", "TCODE_MODEL_CONTEXT_CHECKPOINT_CHARS", "TCODE_MODEL_CONTEXT_MAX_PREDICTED_LATENCY_MS",
            "TCODE_MODEL_CONTEXT_INPUT_TOKENS_PER_SECOND", "TCODE_MODEL_CONTEXT_REPETITION_RATIO", "TCODE_MODEL_CONTEXT_REPETITION_MIN_TOKENS",
            "TCODE_DESKTOP_MCP_CONFIG", "TCODE_DESKTOP_MANAGED_JOB_PROTOCOL",
            "TCODE_AGENT_REACH_PYTHON", "TCODE_AGENT_REACH_CHANNELS",
            "TCODE_DESKTOP_PAUSE_REMOTE_SERVICES", "TCODE_DESKTOP_ARTIFACT_SERVICE_URL",
            "TCODE_DESKTOP_DEV_LOCAL_SERVICES",
            "TCODE_DESKTOP_ALLOW_HOST_TMP", "TCODE_DESKTOP_CONTAINER_IMAGE",
            "TCODE_DESKTOP_CONTAINER_PROFILES", "TCODE_RESEARCH_ENABLED",
            "TCODE_AUTO_MEMORY_ENABLED", "TCODE_RESEARCH_CONTINUATION_ENABLED",
            "TCODE_RESEARCH_PACK_IMPORT_RECOVERY_ENABLED",
            "TCODE_RESEARCH_ATTRIBUTION_ENABLED", "TCODE_RESEARCH_TOPICS_ENABLED",
            "TCODE_RESEARCH_EPISODES_ENABLED", "TCODE_RESEARCH_KNOWLEDGE_LINKS_ENABLED",
            "TCODE_EVIDENCE_BACKGROUND_INDEX", "TCODE_EVIDENCE_SEMANTIC_SEARCH",
            "TCODE_ONTOLOGY_DISABLE_DOMAIN_PLUGINS",
        }
        if path.name == "desktop.env" or env.get("TCODE_DESKTOP_ENV_FILE"):
            public.update({"TCODE_ARTIFACT_IMPORT_ACCESS", "TCODE_ARTIFACT_UPLOAD_ACCESS",
                           "TCODE_MANAGED_JOB_PROTOCOL", "TCODE_RESEARCH_DECISION_MODE",
                           "TCODE_RESEARCH_MODEL_RATES", "TCODE_RESEARCH_PACK_ENABLED",
                           "TCODE_RESEARCH_PACK_IMPORT_ENABLED"})
        # An operator may disable job viewers. Never opt into general App
        # resource or tool access by importing a Web server's environment.
        if data.get("TCODE_MCP_APPS_ENABLED", "").lower() in {"0", "false", "no", "off"}:
            env["TCODE_MCP_APPS_ENABLED"] = "0"
        env.update({k: data[k] for k in public if k in data})
        return
    load_env_file(env, path, protected_keys=set(env) | {"TCODE_OWNER_FD", "TCODE_HOST_REGISTRY"})
    if not desktop and env.get("TCODE_MCP_PROFILE") in {"job-protocol-only", "job_protocol_only"}:
        base = Path(env.get("TCODE_CONFIG_ROOT") or project / ".tcode-local")
        env["TCODE_MCP_CONFIG"] = str(base / "mcp_job_protocol_only.json")


def _stop_remaining_group(group: int) -> bool:
    """The wrapper may have died before installing its cleanup traps."""
    try:
        os.killpg(group, signal.SIGTERM)
    except ProcessLookupError:
        return False
    for _ in range(30):
        try:
            os.killpg(group, 0)
        except ProcessLookupError:
            return True
        time.sleep(.05)
    try:
        os.killpg(group, signal.SIGKILL)
    except ProcessLookupError:
        pass
    return True


def supervise(project: Path, args) -> None:
    control = current()
    assert control is not None
    child = subprocess.Popen([
        "/bin/bash", str(project / "scripts/start_web.sh"), "--owned",
        "--host", args.host, "--port", str(args.port), "--workdir", str(control.root),
    ], start_new_session=True, **child_options())
    previous = {}
    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.signal(sig, lambda *_: child.terminate())
        result = child.wait()
    finally:
        try:
            if child.poll() is None:
                child.terminate()
                child.wait()
            interrupted = _stop_remaining_group(child.pid)
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
    if result != 0 or interrupted:
        raise Blocked("deployment_interrupted")
