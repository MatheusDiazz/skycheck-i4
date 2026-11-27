"""``uv run python -m evals.run <name>|all [--limit N] [--out PATH]`` (from services/api).

Registered evals write ``<repo>/evals/results/<name>.json``. Other lanes add theirs to
``EVALS`` (weather, traffic, pirep, injection).
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from evals import briefing, injection, pirep, qa, traffic

EVALS: dict[str, Callable[..., dict[str, Any]]] = {
    "briefing": briefing.run,
    "traffic": traffic.run,
    "pirep": pirep.run,
    "injection": injection.run,
    "qa": qa.run,
}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="evals.run")
    ap.add_argument("name", choices=[*EVALS, "all"])
    ap.add_argument("--limit", type=int, default=None, help="run only the first N cases")
    ap.add_argument("--out", type=Path, default=None, help="result path (single eval only)")
    args = ap.parse_args(argv)
    names = list(EVALS) if args.name == "all" else [args.name]
    ok = True
    for name in names:
        kw: dict[str, Any] = {"limit": args.limit}
        if args.out is not None and len(names) == 1:
            kw["out"] = args.out
        res = EVALS[name](**kw)
        ok = ok and bool(res.get("targets_met", True))
        summary = {k: res.get(k) for k in ("eval", "model", "set_size", "cases_run", "targets_met")}
        print(json.dumps({**summary, "metrics": res.get("metrics")}, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
