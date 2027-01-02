#!/usr/bin/env python3
"""检查接口契约、真实入口和限时回归。"""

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

from scripts.dshlib import smoke, test_runner
from scripts.dshlib.common import sync_generated_files


def _contracts_command(*, check: bool) -> int:
    """检查或更新受版本控制的 Provider 和 SDK 契约快照。"""
    from tcode_agent.runtime.provider_api import provider_api_catalog_document
    from scripts.dshlib.sdk_readiness import plugin_sdk_public_contract, plugin_sdk_v1_readiness_document

    root = REPO_ROOT
    directory = Path("tcode_agent/plugins/contracts")
    policy = directory / "plugin_api_v1.json"
    if not (root / policy).is_file():
        print(f"[dsh:contracts] 契约源文件缺失，请从版本库恢复 {policy.as_posix()}", file=sys.stderr)
        return 1
    readiness = plugin_sdk_v1_readiness_document(root)
    documents = {
        "provider_api_internal_v1.json": provider_api_catalog_document(),
        "plugin_sdk_v1_readiness.json": readiness,
        policy.name: plugin_sdk_public_contract(root / policy, readiness),
    }
    outputs = {
        root / directory / filename: json.dumps(document, ensure_ascii=False, indent=2) + "\n"
        for filename, document in documents.items()
    }
    if not sync_generated_files(root, outputs, check=check):
        print("请运行 python scripts/dsh.py contracts 更新契约。", file=sys.stderr)
        return 1
    print(f"[dsh:contracts] mode={'check' if check else 'write'} files={len(documents)}")
    return 0


def _verify_command(args: argparse.Namespace) -> int:
    if args.tier == "full" and args.include:
        raise ValueError("full 不能与 --include 一起使用")
    result = _contracts_command(check=True)
    if result:
        return result
    root = REPO_ROOT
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
                "--tier",
                args.tier,
                *(item for module in args.include for item in ("--include", module)),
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

    print(f"[dsh:verify] contracts=passed smoke={'skipped' if args.skip_smoke else 'passed'} "
          f"tests={'skipped' if args.skip_tests else 'passed'} tier={args.tier}")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    """构建统一的 DSH 参数解析器。"""

    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    contracts_parser = subparsers.add_parser("contracts", help="更新或检查 Provider 和 SDK 契约")
    contracts_parser.add_argument("--check", action="store_true")
    contracts_parser.set_defaults(handler=lambda args: _contracts_command(check=args.check))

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

    verify_parser = subparsers.add_parser("verify", help="检查契约，依次执行真实入口和限时回归")
    verify_parser.add_argument("--tier", choices=test_runner.TIERS, default="quick",
                               help="回归范围，默认为 quick")
    verify_parser.add_argument("--include", action="append", default=[],
                               help="在 quick 或 core 之外追加受影响的测试模块，可重复")
    verify_parser.add_argument("--skip-smoke", action="store_true")
    verify_parser.add_argument("--skip-tests", action="store_true")
    verify_parser.add_argument("--scenario-timeout-seconds", type=float, default=45.0)
    verify_parser.add_argument("--smoke-timeout-seconds", type=float, default=120.0)
    verify_parser.add_argument("--test-module-timeout-seconds", type=float, default=180.0)
    verify_parser.add_argument("--test-total-timeout-seconds", type=float, default=3600.0)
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
