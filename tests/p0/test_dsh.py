"""Clean checkouts must not depend on a developer's reports or configuration."""

import json
from pathlib import Path

import pytest

from scripts import dsh, generate_web_protocol as protocol
from scripts.dshlib import smoke, test_runner


def test_missing_configured_module_is_not_a_partial_success(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(test_runner, "repo_root", lambda: tmp_path)
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\n'
        'testpaths = ["tests/test_needed.py"]\n'
    )
    (tmp_path / "tests").mkdir()
    assert dsh.main(["test"]) == 2
    error = capsys.readouterr().err
    assert "tests/test_needed.py" in error
    (tmp_path / "tests/test_needed.py").touch()
    (tmp_path / "tests/test_research_inquiry_study.py").touch()
    assert test_runner._discover_test_modules(tmp_path, framework="pytest", includes=[]) == ["tests.test_needed"]
    local = "tests.test_research_inquiry_study"
    for framework in ("pytest", "unittest"):
        assert local not in test_runner._discover_test_modules(tmp_path, framework=framework, includes=["tests.*"])
        assert local in test_runner._discover_test_modules(tmp_path, framework=framework, includes=[local])
    (tmp_path / "pyproject.toml").unlink()
    assert dsh.main(["test", "--tier", "full", "--list"]) == 2


def test_preview_and_public_tiers_do_not_import_or_run_tests(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(test_runner, "_run_process", lambda *a, **kw: pytest.fail("unexpected test run"))
    monkeypatch.setattr(dsh, "_contracts_command", lambda **kw: pytest.fail("unexpected verification"))
    report = tmp_path / "report.json"

    def preview(*options):
        assert dsh.main(["test", "--list", "--report", str(report), *options]) == 0
        assert not report.exists()
        header, *modules = capsys.readouterr().out.splitlines()
        assert len(set(modules)) == len(modules)
        return header, set(modules)

    header, quick = preview()
    assert "tier=quick" in header and quick == {
        "tests.p0.test_ci", "tests.p0.test_dsh", "tests.p0.test_public_release",
    }
    extra = "tests.test_goal_async_results"
    assert preview("--include", extra)[1] == {extra}
    assert preview("--tier", "quick", "--include", extra)[1] == quick | {extra}
    header, full = preview("--tier", "full")
    assert "marker=all" in header
    assert full == set(test_runner._discover_test_modules(dsh.REPO_ROOT, framework="pytest", includes=[]))
    assert {"tests.p1a.test_local", "tests.p1b.test_assets", "tests.test_cli_acp",
            "tests.acceptance.test_experiment_runs", "tests.acceptance.test_generic_presentation"} <= full
    core = {m for m in full if m.startswith("tests.p0.")}
    assert quick < core < full
    assert preview("--tier", "core", "--include", extra)[1] == core | {extra}
    assert dsh.main(["test", "--exclude", extra, "--list"]) == 2
    assert dsh.main(["test", "--framework", "unittest", "--list"]) == 2
    assert dsh.main(["test", "--tier", "full", "--exclude", extra, "--list"]) == 2
    assert dsh.main(["test", "--tier", "full", "--include", extra, "--list"]) == 2
    assert dsh.main(["verify", "--tier", "full", "--include", extra]) == 2


def test_special_runs_are_explicit_and_report_the_actual_filter(tmp_path, monkeypatch):
    commands = []

    def record(command, **kwargs):
        commands.append(command)
        return test_runner.ProcessOutcome("passed", 0, 0.1, "")

    monkeypatch.setattr(test_runner, "_run_process", record)
    report = tmp_path / "report.json"
    args = ["test", "--report", str(report)]
    for tier, (modules, variables) in test_runner._SPECIAL.items():
        for variable in variables:
            monkeypatch.delenv(variable, raising=False)
        commands.clear()
        assert dsh.main([*args, "--tier", tier]) == 2
        assert not commands
        monkeypatch.setenv(variables[0], "configured")
        assert dsh.main([*args, "--tier", tier]) == 0
        result = json.loads(report.read_text())
        assert result["tier"] == result["filters"]["marker"] == tier
        assert {r["target"] for r in result["records"]} == set(modules)
        assert all(cmd[-3:-1] == ["-m", tier] for cmd in commands)
    commands.clear()
    assert dsh.main([*args, "--include", "tests.test_research_runtime"]) == 0
    assert len(commands) == 1 and commands[0][-2].startswith("not (")
    assert all(tier in commands[0][-2] for tier in test_runner._SPECIAL)


def test_web_protocol_reports_missing_and_changed_files_together(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(protocol, "REPO_ROOT", tmp_path)
    for name in ("DEFAULT_SCHEMA_PATH", "DEFAULT_TYPES_PATH", "V2_SCHEMA_PATH", "V2_TYPES_PATH"):
        monkeypatch.setattr(protocol, name, tmp_path / name)
    assert protocol.generate()
    protocol.DEFAULT_SCHEMA_PATH.unlink()
    protocol.V2_TYPES_PATH.write_text("stale")
    protocol.V2_SCHEMA_PATH.write_bytes(b"\xff")
    protocol.DEFAULT_TYPES_PATH.write_bytes(protocol.DEFAULT_TYPES_PATH.read_bytes().replace(b"\n", b"\r\n"))
    assert not protocol.generate(check=True)
    error = capsys.readouterr().err
    assert "文件缺失：DEFAULT_SCHEMA_PATH" in error and "内容漂移：V2_TYPES_PATH" in error
    assert "内容漂移：V2_SCHEMA_PATH" in error and "DEFAULT_TYPES_PATH" not in error
    assert not protocol.DEFAULT_SCHEMA_PATH.exists() and protocol.V2_TYPES_PATH.read_text() == "stale"
    assert protocol.generate() and protocol.generate(check=True)


def test_contract_policy_is_not_a_regenerable_file(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(dsh, "REPO_ROOT", tmp_path)
    for args in (["contracts"], ["contracts", "--check"]):
        assert dsh.main(args) == 1
        assert "请从版本库恢复" in capsys.readouterr().err
    assert not (tmp_path / "tcode_agent").exists()

    policy = tmp_path / "tcode_agent/plugins/contracts/plugin_api_v1.json"
    policy.parent.mkdir(parents=True)
    for content in (b"{}", b"{", b"\xff"):
        policy.write_bytes(content)
        assert dsh.main(["contracts"]) == 2
        assert policy.name in capsys.readouterr().err
        assert list(policy.parent.iterdir()) == [policy] and policy.read_bytes() == content


def test_smoke_children_only_use_fixture_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "local-only")
    monkeypatch.setenv("HTTPS_PROXY", "http://invalid.invalid")
    monkeypatch.setenv("TCODE_CONFIG_ROOT", "/outside")
    stub = smoke.StubServices()
    try:
        stub.start()
        setup = smoke._prepare_environment(tmp_path, stub)
        env = smoke._base_env(setup)
        assert "OPENAI_API_KEY" not in env and "HTTPS_PROXY" not in env
        assert Path(env["TCODE_CONFIG_ROOT"]) == setup.config_root
        assert "127.0.0.1" in env["NO_PROXY"] == env["no_proxy"]
    finally:
        stub.close()
