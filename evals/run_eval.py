#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path


EVAL_ROOT = Path(__file__).resolve().parent
TCODE_ROOT = EVAL_ROOT.parent
if str(TCODE_ROOT) not in sys.path:
    sys.path.insert(0, str(TCODE_ROOT))
if str(EVAL_ROOT) not in sys.path:
    sys.path.insert(0, str(EVAL_ROOT))

from core.report import print_summary, summarize_jsonl
from core.runner import run_eval


def _slug(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", value.strip()).strip("-") or "agent"


def main(*, default_dataset: str | None = None, prefix: str = "", max_tasks: int = 0, timeout: int = 900) -> int:
    parser = argparse.ArgumentParser(
        description="Run TCode agent eval tasks and write JSONL results.",
    )
    parser.add_argument("--dataset", type=Path, default=default_dataset,
                        help="JSONL input, relative to --workdir or absolute")
    parser.add_argument("--adapter", default="fixture", choices=["fixture", "tcode", "command"])
    parser.add_argument("--agent", default="fixture")
    parser.add_argument("--model", default="")
    parser.add_argument("--trials", type=int, default=1)
    parser.add_argument("--out", default="")
    parser.add_argument("--workdir", default=str(TCODE_ROOT))
    parser.add_argument("--command", default="")
    parser.add_argument("--timeout", type=int, default=timeout)
    parser.add_argument("--max-tasks", type=int, default=max_tasks)
    args = parser.parse_args()

    workdir = Path(args.workdir).expanduser().resolve()
    # Use the distributed synthetic cases for an offline smoke run, even on hosts with private datasets.
    dataset = args.dataset
    if dataset is None:
        dataset = (EVAL_ROOT / "datasets/source_receipts_smoke.jsonl" if args.adapter == "fixture"
                   else Path("evals/datasets/lite.jsonl"))
    dataset = (workdir / dataset.expanduser()).resolve()
    if not dataset.is_file():
        parser.error(f"dataset unavailable: {dataset}. Specify a JSONL file with --dataset.")
    if args.out.strip():
        out = (workdir / Path(args.out).expanduser()).resolve()
    elif prefix:
        out = EVAL_ROOT / "results" / f"{prefix}-{_slug(args.adapter)}-{_slug(args.agent)}.jsonl"
    else:
        out = workdir / "evals/results/latest.jsonl"
    if out.resolve() == dataset:
        parser.error("--out must be different from --dataset.")

    result_path = run_eval(
        dataset=dataset,
        adapter=args.adapter,
        agent=args.agent,
        model=args.model,
        trials=max(1, args.trials),
        out=out,
        workdir=workdir,
        command=args.command,
        timeout=max(1, args.timeout),
        max_tasks=max(0, args.max_tasks),
    )

    summary = summarize_jsonl(result_path)
    summary_path = result_path.with_suffix(result_path.suffix + ".summary.json")
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print_summary(summary)
    print(f"results: {result_path}")
    print(f"summary: {summary_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

