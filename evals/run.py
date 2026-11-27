"""Run implemented offline evaluations from the repository root."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from skycheck.clock import SystemClock

from evals.briefing import DEFAULT_CASES, run_evaluation


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("name", choices=("briefing", "all"))
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    parser.add_argument(
        "--output", type=Path, default=Path(__file__).with_name("results") / "briefing.json"
    )
    args = parser.parse_args(argv)
    try:
        report = run_evaluation(clock=SystemClock(), path=args.cases)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    summary = report["summary"]
    print(json.dumps({"report": str(args.output), **summary}, indent=2, sort_keys=True))
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
