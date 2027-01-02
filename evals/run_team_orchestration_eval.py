#!/usr/bin/env python3
"""Run the team orchestration suite with its existing dataset and report defaults."""

if __package__:
    from .run_eval import main as run
else:
    from run_eval import main as run


def main() -> int:
    return run(
        default_dataset="evals/datasets/team_orchestration_smoke.jsonl",
        prefix="team", max_tasks=3, timeout=1200,
    )


if __name__ == "__main__":
    raise SystemExit(main())

