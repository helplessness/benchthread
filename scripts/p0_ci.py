"""Check public test discovery and Compose expansion without a Docker daemon."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ".github/workflows/protocol-v2.yml"
# Test dependencies outside pytest's default test_*.py collection.
PUBLIC_TEST_INPUTS = """
tests/conftest.py tests/p1a/fixtures/phone-window.cjs
mobile/route_directory.py mobile/worker/worker.example.json
scripts/public_artifacts.py scripts/public_release.py scripts/install_public_hooks.py
scripts/tests/research_schedule_benchmark.py scripts/tests/research_test_channel.py
evals/graders/research_decision.py evals/research_discovery.py
""".split()
# One-file changes exercise both event filters independently.
SAMPLES = PUBLIC_TEST_INPUTS + """compose.yaml Dockerfile scripts/start_web.sh scripts/load_tcode_env.sh
scripts/p0_ci.py desktop/main.cjs web/src/api/sessions.ts desktop/test/p0.test.cjs
tcode_agent/server/static/index.html packages/artifact-sdk/pyproject.toml
packaging/desktop_manifest.py packaging/tcode-backend.spec
desktop/scripts/build-backend-mac.sh packages/artifact-sdk/tests/test_compute_worker.py
tcode_agent/artifact_transport.py examples/third_party_mcp/remote_server.py
tcode_agent/cli.py tests/p0/test_entrypoints.py tests/test_runtime_boundaries.py
plugins/paper_research_workflow/plugin.py config/templates/mcp_agent_config.example.json
pyproject.toml requirements.lock .gitignore docs/RUNNING.md""".split() + [WORKFLOW] + [
    f"tcode_agent/{name}" for name in """
    server/launcher.py server/side_chat_context.py server/project_roots.py
    checkpoint/manager.py workspace_lifecycle.py workspace/file_transfer.py
    mcp/manager_auto.py protocol/models.py runtime/task_runtime_db.py
    runtime/shared_tracker.py tools/builtin/context_expand.py maintenance/guard.py
    agent/agent.py swarm/builder.py session/events.py research/pack_importer.py
    memory/scoped.py learning/manager.py evidence/store.py ontology_host.py
    ontology_core/bundle.py skill/manager.py context/engine.py team/registry.py
    harness/prompt_builder.py scheduled_tasks/service.py workflow/executor.py""".split()
]
COMMANDS = {
    "contract": ("python scripts/p0_ci.py preflight", "python scripts/p0_ci.py compose",
                 "python -m pytest -q", "python scripts/p0_ci.py acceptance",
                 "python scripts/generate_web_protocol.py --check",
                 "python scripts/dsh.py contracts --check"),
    "web": ("npm run check:stage4", "npm test", "npm run build",
            "diff -qr -x .DS_Store dist ../tcode_agent/server/static"),
    "desktop": ("npm test",),
    "artifact-sdk": ("python -m pytest -q -rs packages/artifact-sdk/tests",),
}


def check(ok, reason):
    if not ok:
        raise ValueError(reason)


def sha(value):
    return hashlib.sha256(value).hexdigest()


def run(*args, cwd=ROOT, env=None):
    return subprocess.check_output(args, cwd=cwd, env=env).decode().strip()


def _matches(path, pattern):
    if pattern.endswith("/**"):
        return path.startswith(pattern[:-2])
    # An anchored path keeps a single star within one directory on every OS.
    return PurePosixPath("/" + path).match("/" + pattern)


def routing(workflow, samples):
    jobs = workflow["jobs"]
    for name, commands in COMMANDS.items():
        job = jobs[name]
        check("if" not in job and "continue-on-error" not in job, f"conditional job {name}")
        runs = [step["run"].strip() for step in job["steps"]
                if "run" in step and not {"if", "continue-on-error"} & step.keys()]
        for command in commands:
            check(any(r in (command, command + " --report build/p0-inputs.json",
                            command + " --report build/p0-compose.json") for r in runs),
                  f"missing required command in {name}: {command}")
    rules = workflow["on"]
    check(set(rules["push"]) == {"branches", "paths"}
          and set(rules["push"]["branches"]) == {"main", "new"},
          "push must cover main and new")
    check(set(rules["pull_request"]) == {"paths"}, "unexpected PR filter")
    matched = {}
    for event in ("pull_request", "push"):
        patterns = rules[event]["paths"]
        # Only the simple positive filters used here. Refuse to guess negation,
        # branch exclusions or a one-level '*' spanning a path separator.
        check(all(not p.startswith("!") and ("*" not in p or p.endswith("/**")
                  or p in ("docs/*.md", "requirements*")) for p in patterns), "unsupported event pattern")
        matched[event] = {}
        for path in sorted(set(samples)):
            hits = [p for p in patterns if _matches(path, p)]
            check(hits, f"{event} does not trigger for {path}")
            matched[event][path] = hits[0]
    return {"branches": rules["push"]["branches"], "events": matched, "jobs": COMMANDS}


def check_collection(required, tracked, ignored, nodes):
    check(not ignored, f"ignored inputs: {sorted(ignored)}")
    check(not required - tracked, f"untracked inputs: {sorted(required - tracked)}")
    check(nodes, "empty collection")
    collected = {n.split("::", 1)[0] for n in nodes}
    missing = {p for p in required if p.startswith("tests/") and Path(p).name.startswith("test_")} - collected
    check(not missing, f"not collected: {sorted(missing)}")
    check(not collected - tracked, f"local-only tests: {sorted(collected - tracked)}")


def acceptance_paths():
    tools = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]
    paths = tools["benchthread"]["tests"]["acceptance"]
    check({"tests/p1a", "tests/p1b", "tests/acceptance", "tests/test_cli_acp.py"} <= set(paths),
          "missing desktop, site, scenario or CLI acceptance")
    return paths


def preflight():
    import yaml

    workflow = yaml.load((ROOT / WORKFLOW).read_text(), Loader=yaml.BaseLoader)
    paths = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["pytest"]["ini_options"]["testpaths"]
    check("tests/p0" in paths, "P0 directory missing from pytest defaults")
    acceptance = acceptance_paths()
    required = {p for p in paths + acceptance if p.endswith(".py")}
    required.update(f"tests/p0/{p}.py" for p in (
        "conftest", "test_ci", "test_entrypoints", "test_inventory", "test_recovery",
        "test_research", "test_sessions", "test_tasks", "test_lifecycle",
    ))
    for suite in ("p0", "p1a", "p1b", "acceptance"):
        required.update(p.relative_to(ROOT).as_posix() for p in (ROOT / "tests" / suite).glob("*.py"))
    required.update(f"tests/p1a/{p}.py" for p in (
        "conftest", "test_local", "test_bridges", "test_drafts", "test_knowledge",
        "test_memory", "test_relocate", "test_workflows",
    ))
    required.update(f"tests/p1b/{p}.py" for p in (
        "conftest", "test_assets", "test_devices", "test_execution", "test_identity",
        "test_site_recovery", "test_site_workflows", "test_surface",
    ))
    required.update(f"tcode_agent/server/{p}.py" for p in (
        "desktop_authorization", "registration", "server_discovery", "site_boundary",
        "site_history", "site_identity", "site_policy", "site_wiki",
    ))
    required.update(PUBLIC_TEST_INPUTS)
    required.update([
        "scripts/dsh.py", "scripts/generate_web_protocol.py", "tests/p0/test_dsh.py",
        "scripts/public_policy.py", "scripts/dshlib/common.py", "scripts/dshlib/sdk_readiness.py",
        "scripts/dshlib/test_runner.py", "scripts/sync_web_assets.py",
        "examples/agent-backend-adapter/test_backend.py", "examples/harness-adapter/tests/test_adapter.py",
        "evals/run_eval.py", "evals/run_general_agent_eval.py", "evals/run_team_orchestration_eval.py",
        "evals/datasets/source_receipts_smoke.jsonl", "evals/datasets/approval_trace_smoke.jsonl",
        "tcode_agent/plugins/contracts/plugin_api_v1.json",
        "tcode_agent/plugins/contracts/plugin_sdk_v1_readiness.json",
        "tcode_agent/plugins/contracts/provider_api_internal_v1.json",
        "tcode_agent/protocol/schema/web-protocol-v1.schema.json",
        "tcode_agent/protocol/v2/schema/protocol.schema.json",
        "web/src/api/generated/protocol.ts", "web/src/protocol/generated.ts",
    ])
    required.update(["desktop/server-connections.cjs",
                     "desktop/site-store.cjs", "desktop/site-transport.cjs",
                     "desktop/test/site-connections.test.cjs", "web/src/siteSession.ts",
                     "web/src/desktop-app/SiteConnections.tsx", "web/src/web/SiteAccess.tsx",
                     "web/src/web/SiteManagement.tsx", "web/src/web/SharedReading.tsx",
                     "tcode_agent/maintenance/site_recovery.py", "tcode_agent/skill/site_catalog.py"])
    required.update(f"desktop/scripts/{p}.cjs" for p in (
        "p1a-credentials", "p1a-draft-faults", "p1a-owner", "p1a-restart",
        "project-account-desktop-e2e", "multi-root-desktop-e2e", "agent-scheduling-e2e",
    ))
    required.update(["scripts/tests/desktop_evidence_fixture.py", "scripts/tests/seed_wiki_evidence.py",
                     "scripts/tests/desktop_project_backend.py", "scripts/tests/seed_session_workspace.py",
                     "scripts/tests/seed_workbench_sidebars.py", "web/src/stores/desktopDraft.test.ts",
                     "desktop/bridge-ipc.cjs", "tcode_agent/server/desktop_identity.py",
                     "tcode_agent/server/desktop_grants.py", "tcode_agent/runtime/local_ipc.py"])
    required.update([WORKFLOW, "pyproject.toml", ".gitignore", "scripts/p0_ci.py",
                     "Dockerfile", "compose.yaml", "scripts/start_web.sh", "scripts/load_tcode_env.sh",
                     "scripts/start_desktop.sh", "scripts/dshlib/smoke.py", "desktop/scripts/p0-workspaces.cjs",
                     "desktop/test/p0.test.cjs", "desktop/backend.sh", "desktop/backend.cjs",
                     "desktop/scripts/p0-recovery.cjs", "desktop/scripts/p0-restart.cjs",
                     "desktop/scripts/workspace-isolation-e2e.cjs"])
    missing = sorted(p for p in required if not (ROOT / p).is_file())
    check(not missing, f"missing inputs: {missing}")
    tracked = set(run("git", "ls-files").splitlines())
    result = subprocess.run(["git", "check-ignore", "--no-index", "-v", "--", *sorted(required)],
                            cwd=ROOT, capture_output=True, text=True)
    check(result.returncode in (0, 1), "cannot check ignore rules")
    ignored = {line.split("\t")[-1] for line in result.stdout.splitlines()
               if not line.split("\t")[0].split(":", 2)[-1].startswith("!")}
    subprocess.run(["bash", "-n", "scripts/start_web.sh"], cwd=ROOT, check=True)
    subprocess.run(["bash", "-n", "scripts/load_tcode_env.sh"], cwd=ROOT, check=True)
    subprocess.run(["bash", "-n", "scripts/start_desktop.sh"], cwd=ROOT, check=True)
    def collect(*targets):
        output = run(sys.executable, "-m", "pytest", "--collect-only", "-q", *targets)
        return [line for line in output.splitlines() if line.startswith("tests/") and "::" in line]

    default, extra = collect(), collect(*acceptance)
    check(default and extra and not set(default).intersection(extra), "empty or overlapping CI suites")
    nodes = default + extra
    check_collection(required, tracked, ignored, nodes)
    return {**routing(workflow, SAMPLES + list(required)), "collection": nodes, "count": len(nodes),
            "tracked": {p: sha((ROOT / p).read_bytes()) for p in sorted(required)}}


def workspace(config, target="/workspace"):
    mounts = [m for m in config["services"]["web"]["volumes"] if m.get("target") == target]
    check(len(mounts) == 1 and not mounts[0].get("read_only"), f"expected one writable {target}")
    mount = mounts[0]
    if mount["type"] == "volume":
        value = config["volumes"][mount["source"]]["name"]
        check(value, "missing volume identity")
    else:
        check(mount["type"] == "bind", "unsupported mount")
        path = Path(mount["source"])
        check(path.is_absolute() and path.is_dir(), "unavailable bind")
        value = path.resolve()
    return mount["type"], value


def conflict(first, second):
    (kind, a), (other, b) = workspace(first), workspace(second)
    check(kind == other, "mixed storage requires host inspection")
    if kind == "volume":
        return a == b
    return a.samefile(b) or a in b.parents or b in a.parents


def compose():
    manifest = ROOT / "compose.yaml"
    env = {k: os.environ[k] for k in ("HOME", "PATH", "DOCKER_CONFIG") if k in os.environ}
    # No inherited Compose project/override variables or local .env files.
    results = {}
    with tempfile.TemporaryDirectory() as folder:
        shared = Path(folder).resolve() / "shared"
        shared.mkdir()
        for name, override, expected in (
            ("default", {}, True),
            ("separate", {}, False),
            ("shared_control", {"volumes": {"operations": {"external": True, "name": "p0-shared"}}}, True),
            ("external", {"volumes": {"workspace": {"external": True, "name": "p0-shared"}}}, True),
            ("bind", {"services": {"web": {"volumes": [
                {"type": "bind", "source": str(shared), "target": "/workspace"}]}}}, True),
        ):
            pair = []
            for index in (1, 2):
                folder_i = shared.parent / f"s{index}"
                (folder_i / "config").mkdir(parents=True, exist_ok=True)
                (folder_i / "settings.env").write_bytes(b"")
                shutil.copyfile(manifest, folder_i / "compose.yaml")
                args = ["docker", "compose", "-f", "compose.yaml"]
                if name != "default":
                    args += ["-p", f"tcode-s{index}"]
                if override:
                    (folder_i / "override.json").write_text(json.dumps(override))
                    args += ["-f", "override.json"]
                port = str(18200 + index)
                config = json.loads(run(*args, "config", "--no-env-resolution", "--format", "json",
                                        cwd=folder_i, env={**env, "TCODE_DOCKER_PORT": port,
                                                           "TCODE_DOCKER_SETUP_DIR": str(folder_i)}))
                check(str(config["services"]["web"]["ports"][0]["published"]) == port, "port mismatch")
                pair.append(config)
            controls = [workspace(config, "/home/tcode") for config in pair]
            check(all(kind == "volume" for kind, _ in controls), "missing operations volume")
            rejected = (conflict(*pair) or controls[0] == controls[1] or
                        any(workspace(config) in controls for config in pair))
            check(rejected == expected, f"unexpected workspace decision: {name}")
            mounts = [workspace(config)[1] for config in pair]
            if name == "default":
                check(mounts == ["benchthread-chat_workspace"] * 2, "default volume changed")
            fixture = json.dumps(override, sort_keys=True).replace(str(shared), "<shared>")
            results[name] = {"rejected": rejected, "mounts": mounts if name != "bind" else ["<shared>"] * 2,
                             "controls": [name for _, name in controls], "override_sha256": sha(fixture.encode())}
    return {"cases": results, "compose_version": run("docker", "compose", "version", env=env),
            "ports": [18201, 18202], "manifest_sha256": sha(manifest.read_bytes())}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["preflight", "compose", "acceptance"])
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    if args.mode == "acceptance":
        raise SystemExit(subprocess.call([sys.executable, "-m", "pytest", "-q", *acceptance_paths()], cwd=ROOT))
    revision = run("git", "rev-parse", "HEAD")
    base = run("git", "rev-list", "--parents", "-n", "1", "HEAD").split()
    diff = subprocess.check_output(["git", "diff", "--no-ext-diff", "--binary",
                                    base[1] if len(base) > 1 else revision, "--"], cwd=ROOT)
    result = {"revision": revision, "parent": base[1] if len(base) > 1 else None,
              "run_id": os.getenv("GITHUB_RUN_ID"), "attempt": os.getenv("GITHUB_RUN_ATTEMPT"),
              "event": os.getenv("GITHUB_EVENT_NAME"), "diff_sha256": sha(diff),
              "rules_sha256": sha(Path(__file__).read_bytes()),
              "workflow_sha256": sha((ROOT / WORKFLOW).read_bytes()),
              "check": args.mode, **(compose() if args.mode == "compose" else preflight())}
    payload = json.dumps(result, indent=2, sort_keys=True) + "\n"
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(payload)
    print(payload, end="")


if __name__ == "__main__":
    main()
