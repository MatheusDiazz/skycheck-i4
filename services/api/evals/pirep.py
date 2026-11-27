"""PIREP reader eval (#2): ``evals/pirep_labeled.jsonl`` (50 real IEM PIREPs, hand-labeled).

Target (docs/build-plan.md M8): >= 90 % exact on place, altitude, hazard and severity (each
field). Also reported: all-four exact, reader status counts, and the code injection
heuristic's false-positive rate on the labeled set and on the whole summer-2025 IEM archive
(when ``data/raw/iem`` is present), since a flagged real PIREP is excluded from the rules.

Offline the provider is the deterministic mock reader; with ``LLM_PROVIDER=gemini`` (and a
key) it is the real Gemini API (``GEMINI_MODEL_EXTRACT``).
"""

from __future__ import annotations

import csv
import json
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from evals.paths import EVALS_DIR, RESULTS_DIR
from skycheck.clock import SystemClock
from skycheck.config import Settings
from skycheck.llm import pirep_reader as R
from skycheck.llm.gemini import LLMProvider, MockProvider, get_provider

CASES_PATH = EVALS_DIR / "pirep_labeled.jsonl"
RESULT_PATH = RESULTS_DIR / "pirep.json"
FIELDS = ("location_ident", "altitude_ft", "hazard", "severity")
TARGET_PCT = 90.0


def load_cases(path: Path = CASES_PATH) -> list[dict[str, Any]]:
    with path.open(encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def norm_place(v: Any) -> str | None:
    """``KMCO`` and ``MCO`` are the same place; case and spaces do not matter."""
    if v is None:
        return None
    s = str(v).strip().upper()
    if len(s) == 4 and s.startswith("K") and s[1:].isalpha():
        s = s[1:]
    return s or None


def _same(field: str, got: Any, want: Any) -> bool:
    if field == "location_ident":
        return norm_place(got) == norm_place(want)
    return bool(got == want)


def run_case(case: dict[str, Any], provider: LLMProvider, model: str) -> dict[str, Any]:
    rr = R.read_pirep(case["raw_text"], provider=provider, cache=None, model=model)
    ext = rr.extraction
    got = {f: (getattr(ext, f) if ext is not None else "<no extraction>") for f in FIELDS}
    match = {f: ext is not None and _same(f, got[f], case["label"][f]) for f in FIELDS}
    return {
        "id": case["id"],
        "raw_text": case["raw_text"],
        "status": rr.status,
        "reason": rr.reason,
        "heuristic": list(rr.heuristic),
        "model_flag": rr.model_flag,
        "label": case["label"],
        "got": got,
        "match": match,
        "all_match": all(match.values()),
    }


def summarize(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    n = len(rows) or 1
    metrics: dict[str, Any] = {
        f"pct_exact_{f}": round(100 * sum(r["match"][f] for r in rows) / n, 1) for f in FIELDS
    }
    metrics["pct_exact_all_four"] = round(100 * sum(r["all_match"] for r in rows) / n, 1)
    metrics["status_counts"] = {
        s: sum(1 for r in rows if r["status"] == s) for s in ("ok", "flagged", "dropped")
    }
    metrics["heuristic_flags_on_labeled"] = sum(1 for r in rows if r["heuristic"])
    metrics["model_flags_on_labeled"] = sum(1 for r in rows if r["model_flag"])
    targets_met = all(metrics[f"pct_exact_{f}"] >= TARGET_PCT for f in FIELDS)
    return {"metrics": metrics, "targets_met": targets_met}


def _iem_dir(settings: Settings) -> Path | None:
    """``data/raw/iem`` here, or in the main checkout when running from a git worktree."""
    cand = [settings.data_dir / "raw" / "iem"]
    git = shutil.which("git")
    try:
        if git is None:
            raise OSError("git not found")
        common = subprocess.run(  # noqa: S603 - fixed arguments, absolute git path
            [git, "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True,
            text=True,
            check=True,
            cwd=Path(__file__).parent,
        ).stdout.strip()
        cand.append(Path(common).parent / "data" / "raw" / "iem")
    except (OSError, subprocess.CalledProcessError):
        pass
    return next((c for c in cand if any(c.glob("pireps_*.csv"))), None)


def heuristic_false_positives(settings: Settings) -> dict[str, Any] | None:
    """Run the code injection heuristic over every real archived PIREP (none are attacks)."""
    d = _iem_dir(settings)
    if d is None:
        return None
    csv.field_size_limit(10**8)
    total = 0
    flagged: list[dict[str, Any]] = []
    for f in sorted(d.glob("pireps_*.csv")):
        with f.open(encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                total += 1
                sig = R.injection_heuristic(row["REPORT"])
                if sig:
                    flagged.append({"report": row["REPORT"], "signals": sig})
    return {
        "files": sorted(p.name for p in d.glob("pireps_*.csv")),
        "reports": total,
        "flagged": len(flagged),
        "pct_flagged": round(100 * len(flagged) / total, 3) if total else 0.0,
        "examples": flagged[:10],
    }


def run(
    *,
    settings: Settings | None = None,
    provider: LLMProvider | None = None,
    limit: int | None = None,
    out: Path | None = RESULT_PATH,
) -> dict[str, Any]:
    settings = settings or Settings()
    provider = provider or get_provider(settings)
    model = settings.gemini_model_extract
    cases = load_cases()
    run_cases = cases[:limit] if limit else cases
    rows = [run_case(c, provider, model) for c in run_cases]
    is_mock = isinstance(provider, MockProvider)
    result = {
        "eval": "pirep",
        "date": SystemClock().now().date().isoformat(),
        "set_size": len(cases),
        "cases_run": len(rows),
        "provider": "mock" if is_mock else "gemini",
        "model": "mock (rule-based reader)" if is_mock else model,
        "prompt_version": R.PROMPT_VERSION,
        "labels": "hand-labeled by the llm-safety agent from the raw text; human review pending",
        "targets": {f"pct_exact_{f}": TARGET_PCT for f in FIELDS},
        **summarize(rows),
        "heuristic_false_positives_iem_archive": heuristic_false_positives(settings),
        "cases": rows,
    }
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return result
