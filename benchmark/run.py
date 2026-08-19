"""Run the OTAS deterministic API benchmark."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

try:
    from .runner import BenchmarkRunner, write_result
except ImportError:  # Direct `python benchmark/run.py` execution.
    from runner import BenchmarkRunner, write_result


DEFAULT_RESULT = Path(__file__).resolve().parent / "results" / "latest.json"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("mock", "live"), default="mock")
    parser.add_argument("--output", default=str(DEFAULT_RESULT))
    args = parser.parse_args(argv)

    runner = BenchmarkRunner.from_environment(args.mode)
    result = runner.run()
    forbidden = [
        os.getenv("OTAS_USER_TOKEN", ""),
        *runner.supplied_agent_keys,
    ]
    path = write_result(result, args.output, forbidden_values=forbidden)
    print(
        json.dumps(
            {
                "mode": result["mode"],
                "completed_tasks": result["counts"]["completed_tasks"],
                "completed_task_sessions": result["counts"][
                    "completed_task_sessions"
                ],
                "accepted_unique_events": result["counts"][
                    "accepted_unique_events"
                ],
                "result": str(path),
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
