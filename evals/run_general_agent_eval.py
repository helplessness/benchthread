#!/usr/bin/env python3
"""Run the general agent suite with its existing dataset and report defaults."""

if __package__:
    from .run_eval import main as run
else:
    from run_eval import main as run


def main() -> int:
    return run(
        default_dataset="evals/datasets/general_agent_smoke.jsonl",
        prefix="general", max_tasks=6, timeout=900,
    )


if __name__ == "__main__":
    raise SystemExit(main())

