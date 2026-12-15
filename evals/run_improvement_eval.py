"""Read-only strategy comparison. This CLI cannot approve or deploy a policy."""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import asdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tcode_agent.atomic_storage import atomic_write_json, atomic_write_text
from tcode_agent.learning.cases import benchmark, load_cases
from tcode_agent.learning.contrast import experiment
from tcode_agent.learning.policy import Policy


async def compare_model(model, policy, trials):
    from evals.core.improvement_claims import paired
    from tcode_agent.providers import create_provider

    provider = create_provider(workdir=str(Path.cwd()), model_ref=model, single_attempt=True)
    try:
        return await paired(provider, policy, trials)
    finally:
        await provider.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, help="local train/holdout decision JSONL")
    parser.add_argument("--export-cases", type=Path, help="save decision cases as JSONL")
    parser.add_argument("--mode", choices=("parallel", "sequential"), default="parallel")
    parser.add_argument("--budget", type=int, choices=(1, 2), default=2)
    parser.add_argument("--out", type=Path, help="full JSON report, otherwise stdout")
    parser.add_argument("--model", help="explicit provider/model for the separate fictional claim test only")
    parser.add_argument("--trials", type=int, choices=range(1, 6), default=1,
                        help="12 additional model requests per trial, only with --model")
    args = parser.parse_args(argv)
    paths = [p.resolve() for p in (args.dataset, args.export_cases, args.out) if p]
    if len(set(paths)) != len(paths):
        parser.error("输入、导出和报告必须使用不同文件")
    if args.trials > 1 and not args.model:
        parser.error("--trials 仅用于显式选择模型的对照")
    cases = load_cases(args.dataset) if args.dataset else benchmark()
    report = experiment(cases, mode=args.mode, budget=args.budget)
    if args.export_cases:
        args.export_cases.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(args.export_cases, "".join(
            json.dumps(asdict(row), ensure_ascii=False) + "\n" for row in cases))
    if args.model:
        # Never send a local dataset to a provider, even when both flags are present.
        report["model_check"] = asyncio.run(compare_model(args.model, Policy(**report["policy"]), args.trials))
        report["model_check"]["model"] = args.model
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(args.out, report, trailing_newline=True)
        delta = report["holdout"]
        print(f"留出样例通过 {delta['before']} → {delta['after']} / {delta['total']}，"
              f"新增失败 {len(delta['losses'])}，报告已写入 {args.out}")
    else:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return report


if __name__ == "__main__":
    main()
