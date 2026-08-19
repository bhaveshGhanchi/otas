"""CLI entry point for the deterministic Patch Crew demo."""

from __future__ import annotations

import argparse
import json

try:
    from .patch_crew import parse_provider_commands, run_patch_crew
except ImportError:  # Direct `python examples/.../run_demo.py` execution.
    from patch_crew import parse_provider_commands, run_patch_crew


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", help="Optional canonical event artifact")
    parser.add_argument(
        "--provider-command",
        action="append",
        default=[],
        metavar="ROLE=COMMAND",
        help="Launch a real, hook-enabled provider command for a role",
    )
    args = parser.parse_args(argv)
    result = run_patch_crew(
        output=args.output,
        provider_commands=parse_provider_commands(args.provider_command),
    )
    print(
        json.dumps(
            {
                "run_id": result["run_id"],
                "status": result["status"],
                "review_attempts": result["review_attempts"],
                "event_count": len(result["events"]),
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
