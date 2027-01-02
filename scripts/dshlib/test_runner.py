#!/usr/bin/env python3
"""以隔离子进程运行有界 unittest/pytest 回归并生成机器可读报告。"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Sequence

if not __package__:
    # The unittest discovery worker also runs this file directly.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.dshlib.common import atomic_write_text, repo_root


REPORT_SCHEMA = "tcode.bounded-unittest-report.v1"
_OUTPUT_TAIL_CHARS = 16_000
TIERS = ("quick", "core", "full")
_QUICK = ("tests.p0.test_ci", "tests.p0.test_dsh", "tests.p0.test_public_release")
# Only the indicated modules are imported for an opt-in run. The matching
# pytest mark selects the cases within them, leaving ordinary tests alone.
_SPECIAL = {
    "upgrade_snapshot": (
        ("tests.p0.test_research_upgrade",),
        ("RESEARCH_COMPAT_ROOT", "RESEARCH_R4_ROOT", "RESEARCH_R8_ROOT",
         "RESEARCH_R12_ROOT", "RESEARCH_R16_ROOT", "RESEARCH_R20_ROOT"),
    ),
}


@dataclass(frozen=True, slots=True)
class ProcessOutcome:
    """保存单个隔离测试目标的有界执行结果。

    属性:
        status: ``passed``、``failed`` 或 ``timeout``。
        return_code: 子进程退出码；硬超时时为 ``None``。
        duration_seconds: 从启动到退出或终止的单调时钟耗时。
        output_tail: 合并标准输出和错误输出后的有界尾部诊断。
    """

    status: str
    return_code: int | None
    duration_seconds: float
    output_tail: str


def _discover_test_modules(
    project_root: Path, *, framework: str, includes: Sequence[str],
) -> list[str]:
    """两个框架共用公开测试清单。只有明确点名模块时才允许加载本地测试。"""
    settings = project_root / "pyproject.toml"
    paths: list[str] = []
    if settings.is_file():
        with settings.open("rb") as stream:
            tools = tomllib.load(stream).get("tool", {})
        paths.extend(tools.get("pytest", {}).get("ini_options", {}).get("testpaths") or [])
        paths.extend(tools.get("benchthread", {}).get("tests", {}).get("acceptance", []))
    if not paths and not includes:
        raise ValueError("pyproject.toml 缺少公开测试路径 testpaths")
    for pattern in includes:
        parts = pattern.split(".")
        if parts[0] != "tests":
            continue
        # unittest 可以在完整模块名后指定类和方法。
        for end, part in enumerate(parts[1:], 2):
            if not part.isidentifier():
                break
            if framework != "unittest" and end != len(parts):
                continue
            if not (part.startswith("test_") or part.endswith("_test")):
                continue
            candidate = Path(*parts[:end]).with_suffix(".py")
            if (project_root / candidate).is_file():
                paths.append(candidate.as_posix())
                break

    # A full run must not silently lose modules from the configured suite.
    if not includes:
        missing = [p for p in paths if not (project_root / p).exists()]
        if missing:
            raise ValueError(f"pytest 配置的测试路径缺失：{', '.join(missing)}")

    files: set[Path] = set()
    for location in paths:
        path = project_root / location
        if path.is_file():
            files.add(path)
        elif path.is_dir():
            for pattern in ("test_*.py", "*_test.py"):
                files.update(candidate for candidate in path.rglob(pattern) if candidate.is_file())
    return sorted(".".join(path.relative_to(project_root).with_suffix("").parts) for path in files)


def _matches_any(value: str, patterns: Iterable[str]) -> bool:
    """判断名称是否匹配任一 shell 风格过滤模式。"""

    return any(fnmatch.fnmatchcase(value, pattern) for pattern in patterns)


def _select_modules(
    modules: Iterable[str],
    *,
    includes: Sequence[str],
    excludes: Sequence[str],
) -> list[str]:
    """应用 include/exclude 规则选择待加载测试模块。

    test 粒度下先选择方法所属模块，展开后再对方法进行精确过滤。
    exclude 若直接命中模块则跳过整个模块。
    """

    selected: list[str] = []
    for module in modules:
        included = not includes or _matches_any(module, includes) or any(
            pattern.startswith(f"{module}.") for pattern in includes
        )
        excluded = _matches_any(module, excludes)
        if included and not excluded:
            selected.append(module)
    return selected


def _flatten_suite(suite: unittest.TestSuite) -> list[unittest.TestCase]:
    """递归展开 unittest suite，保留 loader 产生的稳定测试顺序。"""

    flattened: list[unittest.TestCase] = []
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            flattened.extend(_flatten_suite(item))
        else:
            flattened.append(item)
    return flattened


def _list_test_ids(module: str) -> list[str]:
    """导入一个测试模块并返回其中所有稳定 unittest 标识。

    参数:
        module: 形如 ``tests.test_example`` 的模块名。

    异常:
        RuntimeError: unittest loader 在导入或解析模块时记录错误。
    """

    loader = unittest.defaultTestLoader
    suite = loader.loadTestsFromName(module)
    if loader.errors:
        raise RuntimeError("\n".join(loader.errors))
    return [test.id() for test in _flatten_suite(suite)]


def _read_output_tail(stream) -> str:
    tail = ""
    has_text = False
    while chunk := stream.read(64 * 1024):
        has_text = has_text or bool(chunk.strip())
        tail = (tail + chunk)[-_OUTPUT_TAIL_CHARS:]
    return tail if has_text else ""


def _signal_process(process: subprocess.Popen, *, force: bool = False) -> None:
    try:
        if os.name != "nt":
            os.killpg(process.pid, signal.SIGKILL if force else signal.SIGTERM)
        elif force:
            process.kill()
        else:
            process.terminate()
    except ProcessLookupError:
        pass


def _run_process(
    command: Sequence[str],
    *,
    cwd: Path,
    timeout_seconds: float,
) -> ProcessOutcome:
    """运行单个隔离子进程，并在超时后终止整个目标。

    参数:
        command: 不经过 shell 展开的命令和参数。
        cwd: 子进程工作目录。
        timeout_seconds: 本目标允许的最大墙钟时间。

    返回:
        包含状态、退出码、耗时和有界输出的不可变结果。
    """

    started = time.monotonic()
    environment = dict(os.environ)
    existing_pythonpath = str(environment.get("PYTHONPATH") or "").strip()
    environment["PYTHONPATH"] = (
        f"{cwd}{os.pathsep}{existing_pythonpath}" if existing_pythonpath else str(cwd)
    )
    timed_out = False
    with subprocess.Popen(
        list(command),
        cwd=cwd,
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
        start_new_session=os.name != "nt",
    ) as process, ThreadPoolExecutor(max_workers=2) as pool:
        readers = [pool.submit(_read_output_tail, stream) for stream in (process.stdout, process.stderr)]

        def collect(timeout=None):
            deadline = time.monotonic() + timeout if timeout is not None else None

            def remaining():
                return None if deadline is None else max(0.0, deadline - time.monotonic())

            tails = [reader.result(timeout=remaining()) for reader in readers]
            process.wait(timeout=remaining())
            return tails

        try:
            try:
                tails = collect(max(0.1, float(timeout_seconds)))
            except (subprocess.TimeoutExpired, TimeoutError):
                timed_out = True
                _signal_process(process)
                try:
                    tails = collect(2.0)
                except (subprocess.TimeoutExpired, TimeoutError):
                    _signal_process(process, force=True)
                    tails = collect()
        finally:
            if process.returncode is None:
                _signal_process(process, force=True)
    status = "timeout" if timed_out else "passed" if process.returncode == 0 else "failed"
    return ProcessOutcome(
        status=status,
        return_code=None if timed_out else process.returncode,
        duration_seconds=round(time.monotonic() - started, 6),
        output_tail="\n".join(part for part in tails if part)[-_OUTPUT_TAIL_CHARS:],
    )


def _worker_test_ids(
    module: str,
    *,
    project_root: Path,
    timeout_seconds: float,
) -> tuple[list[str], ProcessOutcome]:
    """在有界隔离进程中展开一个模块的测试标识。

    返回:
        ``(测试标识列表, 进程结果)``。解析失败时列表为空，进程结果保留
        导入错误、超时或协议错误诊断。
    """

    with tempfile.TemporaryDirectory(prefix="tcode-dsh-test-ids-") as directory:
        output = Path(directory) / "ids.json"
        outcome = _run_process(
            [sys.executable, str(Path(__file__).resolve()), "--worker-list", module, "--worker-output", str(output)],
            cwd=project_root,
            timeout_seconds=timeout_seconds,
        )
        if outcome.status != "passed":
            return [], outcome
        try:
            test_ids = json.loads(output.read_text(encoding="utf-8"))
            if not isinstance(test_ids, list) or not all(isinstance(item, str) and item.strip() for item in test_ids):
                raise ValueError("invalid test IDs")
        except (OSError, ValueError):
            return [], ProcessOutcome(
                status="failed",
                return_code=outcome.return_code,
                duration_seconds=outcome.duration_seconds,
                output_tail=f"{outcome.output_tail}\n测试枚举子进程未返回合法测试列表。"[-_OUTPUT_TAIL_CHARS:],
            )
        return test_ids, outcome


def _target_command(
    *,
    framework: str,
    target: str,
    module: str,
    project_root: Path,
    marker: str = "",
) -> list[str]:
    """构造 unittest 或 pytest 的无 shell 隔离执行命令。

    参数:
        framework: 已校验的 ``unittest`` 或 ``pytest``。
        target: unittest 模块名或具体测试标识。
        module: 目标所属的 Python 测试模块名。
        project_root: 用于解析 pytest 文件路径的仓库根目录。
        marker: pytest 用例筛选表达式。

    返回:
        可直接交给 ``subprocess`` 的命令参数列表。
    """

    if framework == "pytest":
        module_path = project_root.joinpath(*module.split(".")).with_suffix(".py")
        selector = ["-m", marker] if marker else []
        return [sys.executable, "-m", "pytest", "-q", *selector, str(module_path)]
    return [sys.executable, "-m", "unittest", "-v", target]


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """登记有界测试协调器的参数。"""

    parser.add_argument("--tier", choices=(*TIERS, *_SPECIAL),
                        help="pytest 默认 quick，单独用 --include 仅运行指定模块，完整回归用 full")
    parser.add_argument("--list", action="store_true", dest="list_only",
                        help="只列出模块和筛选条件，不导入测试或启动子进程")
    parser.add_argument(
        "--granularity",
        choices=("module", "test"),
        default="module",
        help="module 较快；test 为每个测试方法提供独立硬超时",
    )
    parser.add_argument(
        "--framework",
        choices=("unittest", "pytest"),
        default="pytest",
        help="默认使用 pytest 的 module 粒度。使用 unittest 时需通过 --include 选择目标",
    )
    parser.add_argument(
        "--include",
        action="append",
        default=[],
        help="匹配测试模块的 shell 模式，test 粒度也可匹配方法。每个模式都须命中目标",
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        help="从 --include 选定的模块中排除匹配目标，可重复提供",
    )
    parser.add_argument("--target-timeout-seconds", type=float, default=180.0)
    parser.add_argument("--discovery-timeout-seconds", type=float, default=30.0)
    parser.add_argument("--total-timeout-seconds", type=float, default=1800.0)
    parser.add_argument(
        "--report",
        type=Path,
        default=Path("build/test-reports/bounded-unittest.json"),
    )


def _validate_positive_timeout(value: float, name: str) -> float:
    """校验命令行超时为有限正数并返回规范浮点值。"""

    normalized = float(value)
    if normalized <= 0 or normalized != normalized or normalized == float("inf"):
        raise ValueError(f"{name} 必须是有限正数")
    return normalized


def _test_plan(project_root: Path, args: argparse.Namespace) -> tuple[str, list[str], str]:
    """Resolve public tiers before discovery. A named tier may never be silently narrowed."""
    if args.exclude and not args.include:
        raise ValueError("--exclude 必须配合 --include 使用，避免意外运行全部模块")
    if args.framework == "unittest":
        if args.tier:
            raise ValueError("--tier 仅适用于 pytest")
        if not args.include:
            raise ValueError("unittest 需要通过 --include 选择测试目标")
        tier = "unittest"
    else:
        tier = args.tier or ("targeted" if args.include else "quick")
    if args.tier and args.exclude:
        raise ValueError("分级回归不能用 --exclude 缩小范围，请改用 --include 指定模块")
    if tier in ("full", *_SPECIAL) and args.include:
        raise ValueError(f"{tier} 不能与 --include 一起使用")

    explicit = args.include if tier in ("targeted", "unittest") else ()
    available = _discover_test_modules(project_root, framework=args.framework, includes=explicit)
    marker = ""
    if tier in _SPECIAL:
        includes, variables = _SPECIAL[tier]
        missing = [name for name in variables if not os.environ.get(name)]
        if not args.list_only and missing:
            if len(missing) == len(variables):
                raise ValueError(f"{tier} 需要设置至少一个环境变量：{', '.join(variables)}")
            print(f"[dsh:test] 缺少以下历史快照，对应用例会跳过：{', '.join(missing)}", file=sys.stderr)
        marker = tier
    elif tier in ("quick", "core", "targeted"):
        base = {"quick": _QUICK, "core": ("tests.p0.*",), "targeted": ()}[tier]
        includes = (*base, *args.include)
        marker = f"not ({' or '.join(_SPECIAL)})"
    else:
        includes = tuple(args.include)
    modules = _select_modules(available, includes=includes, excludes=args.exclude)
    if args.granularity == "module":
        unmatched = [p for p in includes if not any(fnmatch.fnmatchcase(m, p) for m in modules)]
        if unmatched:
            raise ValueError(f"未匹配到测试模块：{', '.join(unmatched)}")
    if not modules:
        raise ValueError("没有匹配的测试模块")
    return tier, modules, marker


def _run_coordinator(args: argparse.Namespace) -> int:
    """按指定粒度协调隔离测试、总截止时间和最终报告。"""

    project_root = repo_root()
    if args.framework == "pytest" and args.granularity != "module":
        raise ValueError("pytest 当前只支持 module 粒度")
    target_timeout = _validate_positive_timeout(
        args.target_timeout_seconds, "target timeout"
    )
    discovery_timeout = _validate_positive_timeout(
        args.discovery_timeout_seconds, "discovery timeout"
    )
    total_timeout = _validate_positive_timeout(
        args.total_timeout_seconds, "total timeout"
    )
    tier, modules, marker = _test_plan(project_root, args)
    print(f"[dsh:test] tier={tier} modules={len(modules)} marker={marker or 'all'}", flush=True)
    if args.list_only:
        print("\n".join(modules))
        return 0
    started_wall = datetime.now(timezone.utc)
    started_monotonic = time.monotonic()
    deadline = started_monotonic + total_timeout
    records: list[dict[str, object]] = []
    stopped_by_total_timeout = False

    targets: list[tuple[str, str]] = []
    if args.granularity == "module":
        targets = [(module, module) for module in modules]
    else:
        for module in modules:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                stopped_by_total_timeout = True
                break
            test_ids, discovery_outcome = _worker_test_ids(
                module,
                project_root=project_root,
                timeout_seconds=min(discovery_timeout, remaining),
            )
            if discovery_outcome.status != "passed":
                records.append(
                    {
                        "kind": "discovery",
                        "module": module,
                        "target": module,
                        **asdict(discovery_outcome),
                    }
                )
                continue
            module_included = _matches_any(module, args.include)
            for test_id in test_ids:
                if args.include and not module_included and not _matches_any(test_id, args.include):
                    continue
                if _matches_any(test_id, args.exclude):
                    continue
                targets.append((module, test_id))

    # Discovery errors and timeouts already have their own report.
    if args.granularity == "test" and args.include and not records and not stopped_by_total_timeout:
        selected = {name for pair in targets for name in pair}
        unmatched = [p for p in args.include if not any(fnmatch.fnmatchcase(name, p) for name in selected)]
        if unmatched:
            raise ValueError(f"--include 未匹配到 {args.granularity} 粒度的测试目标：{', '.join(unmatched)}")

    for module, target in targets:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            stopped_by_total_timeout = True
            break
        print(f"[dsh:test] running {target}", flush=True)
        outcome = _run_process(
            _target_command(
                framework=args.framework,
                target=target,
                module=module,
                project_root=project_root,
                marker=marker,
            ),
            cwd=project_root,
            timeout_seconds=min(target_timeout, remaining),
        )
        if outcome.status == "timeout" and remaining <= target_timeout:
            stopped_by_total_timeout = True
        records.append(
            {
                "kind": args.granularity,
                "module": module,
                "target": target,
                **asdict(outcome),
            }
        )

    counts = {
        status: sum(1 for record in records if record.get("status") == status)
        for status in ("passed", "failed", "timeout")
    }
    success = (
        bool(records)
        and counts["failed"] == 0
        and counts["timeout"] == 0
        and not stopped_by_total_timeout
    )
    finished_wall = datetime.now(timezone.utc)
    payload: dict[str, object] = {
        "schema": REPORT_SCHEMA,
        "success": success,
        "framework": args.framework,
        "tier": tier,
        "granularity": args.granularity,
        "started_at": started_wall.isoformat(),
        "finished_at": finished_wall.isoformat(),
        "duration_seconds": round(time.monotonic() - started_monotonic, 6),
        "project_root": str(project_root),
        "timeouts": {
            "target_seconds": target_timeout,
            "discovery_seconds": discovery_timeout,
            "total_seconds": total_timeout,
        },
        "filters": {
            "include": list(args.include),
            "exclude": list(args.exclude),
            "marker": marker,
        },
        "selected_module_count": len(modules),
        "scheduled_target_count": len(targets),
        "completed_target_count": sum(
            1 for record in records if record.get("kind") != "discovery"
        ),
        "stopped_by_total_timeout": stopped_by_total_timeout,
        "counts": counts,
        "records": records,
    }
    report_path = args.report
    if not report_path.is_absolute():
        report_path = project_root / report_path
    atomic_write_text(report_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    print(
        f"[dsh:test] tier={tier} unit={args.granularity} "
        f"success={success} passed={counts['passed']} failed={counts['failed']} "
        f"timeout={counts['timeout']} report={report_path}",
        flush=True,
    )
    return 0 if success else 1


def run(args: argparse.Namespace) -> int:
    """执行有界回归协调器。"""

    try:
        return _run_coordinator(args)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2


def main(argv: Sequence[str] | None = None) -> int:
    """执行内部枚举 worker 或有界回归协调器。"""

    parser = argparse.ArgumentParser(description=__doc__)
    add_arguments(parser)
    parser.add_argument("--worker-list", default="", help=argparse.SUPPRESS)
    parser.add_argument("--worker-output", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.worker_list:
        if args.worker_output is None:
            parser.error("--worker-list requires --worker-output")
        try:
            test_ids = _list_test_ids(str(args.worker_list))
        except Exception as exc:
            print(f"测试枚举失败: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
        payload = json.dumps(test_ids, ensure_ascii=False)
        args.worker_output.write_text(payload, encoding="utf-8")
        return 0
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
