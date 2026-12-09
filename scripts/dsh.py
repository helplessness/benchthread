#!/usr/bin/env python3
"""统一执行 DSH 目录、契约、回放、基线、Smoke 和有界回归。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

# 统一入口必须显式固定仓库根，避免长流程中当前工作目录变化后无法导入项目包。
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from dshlib import baseline, catalog, smoke, test_runner, transcript
from dshlib.common import check_or_write, repo_root


def _absolute_path(value: str | Path, *, root: Path) -> Path:
    """把命令行路径解析为以仓库为基准的绝对路径。"""

    path = Path(value)
    return path if path.is_absolute() else root / path


def _catalog_command(args: argparse.Namespace) -> int:
    """生成或检查唯一的 DSH 当前权威目录。"""

    root = Path(args.root).resolve()
    valid, document = catalog.generate(root, check=bool(args.check))
    summary = document["summary"]
    mode = "check" if args.check else "write"
    print(
        "[dsh:catalog] "
        f"mode={mode} valid={valid} tools={summary['static_tool_count']} "
        f"env={summary['environment_key_count']} transcripts={summary['transcript_case_count']}"
    )
    if args.check and not valid:
        print("DSH 当前目录存在漂移；请运行 python scripts/dsh.py catalog。", file=sys.stderr)
    return 0 if valid else 1


def _contracts_command(args: argparse.Namespace) -> int:
    """检查或更新受版本控制的 Provider 和 SDK 契约快照。"""
    from tcode_agent.runtime.provider_api import provider_api_catalog_document
    from dshlib.sdk_readiness import plugin_sdk_public_contract, plugin_sdk_v1_readiness_document

    root = repo_root()
    directory = Path("tcode_agent/plugins/contracts")
    readiness = plugin_sdk_v1_readiness_document(root)
    documents = {
        "provider_api_internal_v1.json": provider_api_catalog_document(),
        "plugin_sdk_v1_readiness.json": readiness,
        "plugin_api_v1.json": plugin_sdk_public_contract(root / directory / "plugin_api_v1.json", readiness),
    }
    stale = []
    for filename, document in documents.items():
        relative_path = directory / filename
        content = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
        if not check_or_write(root / relative_path, content, check=args.check):
            stale.append(relative_path.as_posix())
    if stale:
        for path in stale:
            print(f"[dsh:contracts] 存在漂移：{path}", file=sys.stderr)
        print("请运行 python scripts/dsh.py contracts 更新契约。", file=sys.stderr)
        return 1
    print(f"[dsh:contracts] mode={'check' if args.check else 'write'} files={len(documents)}")
    return 0


def _transcript_command(args: argparse.Namespace) -> int:
    """更新或只读检查全部 Transcript Fixture。"""

    root = Path(args.root).resolve()
    fixture_root = _absolute_path(args.fixtures, root=root)
    if args.action == "update":
        count = transcript.update_fixtures(fixture_root)
        print(f"[dsh:transcript] action=update cases={count} valid=True")
        return 0
    errors, case_count, event_count = transcript.check_fixtures(fixture_root)
    for error in errors:
        print(error, file=sys.stderr)
    print(
        "[dsh:transcript] "
        f"action=check cases={case_count} events={event_count} valid={not errors}"
    )
    return 1 if errors else 0


def _baseline_command(args: argparse.Namespace) -> int:
    """采集隔离性能、静态规模、真实入口和测试结果基线。"""

    root = Path(args.root).resolve()
    output = _absolute_path(args.output, root=root)
    smoke_report = _absolute_path(args.smoke_report, root=root) if args.smoke_report else None
    test_report = _absolute_path(args.test_report, root=root) if args.test_report else None
    document = baseline.collect_baseline(
        root,
        iterations=max(1, int(args.iterations)),
        smoke_report=smoke_report,
        test_report=test_report,
    )
    baseline.write_baseline(output, document)
    performance = document["performance"]
    print(
        "[dsh:baseline] "
        f"output={output} import_p95_ms={performance['cold_import']['p95_ms']} "
        f"projection_p95_ms={performance['session_event']['projection']['p95_ms']}"
    )
    return 0


def _verify_command(args: argparse.Namespace) -> int:
    """依次执行只读回放、目录漂移、真实入口、回归与基线总门禁。"""

    root = Path(args.root).resolve()
    fixture_root = transcript.default_fixture_root(root)
    errors, _, _ = transcript.check_fixtures(fixture_root)
    for error in errors:
        print(error, file=sys.stderr)
    if errors:
        return 1
    catalog_valid, _document = catalog.generate(root, check=True)
    if not catalog_valid:
        print("DSH 当前目录存在漂移。", file=sys.stderr)
        return 1

    smoke_report = root / "build/test-reports/dsh-real-entry-smoke.json"
    test_report = root / "build/test-reports/dsh-pytest.json"
    if not args.skip_smoke:
        smoke_result = smoke.main(
            [
                "--scenario-timeout-seconds",
                str(args.scenario_timeout_seconds),
                "--total-timeout-seconds",
                str(args.smoke_timeout_seconds),
                "--report",
                str(smoke_report),
            ]
        )
        if smoke_result != 0:
            return smoke_result
    if not args.skip_tests:
        test_result = test_runner.main(
            [
                "--framework",
                "pytest",
                "--granularity",
                "module",
                "--target-timeout-seconds",
                str(args.test_module_timeout_seconds),
                "--total-timeout-seconds",
                str(args.test_total_timeout_seconds),
                "--report",
                str(test_report),
            ]
        )
        if test_result != 0:
            return test_result

    output = root / "build/test-reports/dsh-baseline.json"
    document = baseline.collect_baseline(
        root,
        iterations=max(1, int(args.baseline_iterations)),
        smoke_report=smoke_report if smoke_report.is_file() else None,
        test_report=test_report if test_report.is_file() else None,
    )
    baseline.write_baseline(output, document)
    print(
        "[dsh:verify] success=True "
        f"smoke={'skipped' if args.skip_smoke else 'passed'} "
        f"tests={'skipped' if args.skip_tests else 'passed'} baseline={output}"
    )
    return 0


def _add_common_root(parser: argparse.ArgumentParser) -> None:
    """为子命令增加统一仓库根参数。"""

    parser.add_argument("--root", default=str(repo_root()))


def _build_parser() -> argparse.ArgumentParser:
    """构建统一的 DSH 参数解析器。"""

    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    catalog_parser = subparsers.add_parser("catalog", help="生成或检查当前权威目录")
    _add_common_root(catalog_parser)
    catalog_parser.add_argument("--check", action="store_true")
    catalog_parser.set_defaults(handler=_catalog_command)

    contracts_parser = subparsers.add_parser("contracts", help="更新或检查 Provider 和 SDK 契约")
    contracts_parser.add_argument("--check", action="store_true")
    contracts_parser.set_defaults(handler=_contracts_command)

    transcript_parser = subparsers.add_parser("transcript", help="更新或检查 Transcript")
    _add_common_root(transcript_parser)
    transcript_parser.add_argument("action", choices=("check", "update"))
    transcript_parser.add_argument("--fixtures", default=str(transcript.DEFAULT_FIXTURE_ROOT))
    transcript_parser.set_defaults(handler=_transcript_command)

    smoke_parser = subparsers.add_parser("smoke", help="执行隔离真实入口门禁")
    smoke.add_arguments(smoke_parser)
    smoke_parser.set_defaults(handler=smoke.run, report="build/test-reports/dsh-real-entry-smoke.json")

    test_parser = subparsers.add_parser("test", help="执行有界回归")
    test_runner.add_arguments(test_parser)
    test_parser.set_defaults(
        handler=test_runner.run,
        framework="pytest",
        target_timeout_seconds=120.0,
        report=Path("build/test-reports/dsh-pytest.json"),
    )

    baseline_parser = subparsers.add_parser("baseline", help="采集规模与性能基线")
    _add_common_root(baseline_parser)
    baseline_parser.add_argument("--iterations", type=int, default=5)
    baseline_parser.add_argument("--smoke-report", default="")
    baseline_parser.add_argument("--test-report", default="")
    baseline_parser.add_argument("--output", default=str(baseline.DEFAULT_OUTPUT))
    baseline_parser.set_defaults(handler=_baseline_command)

    verify_parser = subparsers.add_parser("verify", help="执行第一批完整总门禁")
    _add_common_root(verify_parser)
    verify_parser.add_argument("--skip-smoke", action="store_true")
    verify_parser.add_argument("--skip-tests", action="store_true")
    verify_parser.add_argument("--scenario-timeout-seconds", type=float, default=45.0)
    verify_parser.add_argument("--smoke-timeout-seconds", type=float, default=120.0)
    verify_parser.add_argument("--test-module-timeout-seconds", type=float, default=180.0)
    verify_parser.add_argument("--test-total-timeout-seconds", type=float, default=3600.0)
    verify_parser.add_argument("--baseline-iterations", type=int, default=5)
    verify_parser.set_defaults(handler=_verify_command)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """解析统一命令并把可预期输入错误转换为稳定退出码。"""

    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"DSH 命令失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
