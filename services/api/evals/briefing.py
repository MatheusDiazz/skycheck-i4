"""Briefing eval (#4): run ``evals/briefing_cases.jsonl`` through ``write_briefing``.

Targets (docs/build-plan.md M4): 100 % of shown sentences tagged with existing fact ids,
0 wrong numbers in shown briefings, and a fallback or a "data missing" sentence in every
case whose facts carry NO_DATA evidence. ``fallback_required`` cases must fall back.

Offline the provider is the deterministic mock; with ``LLM_PROVIDER=gemini`` (and a key) it
is the real Gemini API (``GEMINI_MODEL_BRIEFING``).
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from evals.paths import EVALS_DIR, RESULTS_DIR
from skycheck.clock import SystemClock
from skycheck.config import Settings
from skycheck.contracts import Fact
from skycheck.llm import briefing as B
from skycheck.llm import checker as C
from skycheck.llm.gemini import LLMProvider, MockProvider, get_provider

CASES_PATH = EVALS_DIR / "briefing_cases.jsonl"
RESULT_PATH = RESULTS_DIR / "briefing.json"
NOW = datetime(2026, 6, 18, 18, 30, tzinfo=UTC)  # the cases' replay time


def load_cases(path: Path = CASES_PATH) -> list[dict[str, Any]]:
    with path.open(encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def _is_number_reason(r: str) -> bool:
    return "number " in r or "time " in r or "unit " in r or "vague quantity" in r


def run_case(case: dict[str, Any], provider: LLMProvider, model: str) -> dict[str, Any]:
    facts = [Fact.model_validate(f) for f in case["facts"]]
    out = B.write_briefing_traced(
        None,
        facts,
        case["flight_color"],
        case["segment_colors"],
        provider=provider,
        cache=None,
        now=NOW,
        flight_id=case["flight_id"],
        model=model,
    )
    b = out.briefing
    ids = {f.id for f in facts}
    tagged = sum(1 for s in b.sentences if s.fact_ids and all(i in ids for i in s.fact_ids))
    # Independent re-check of what would be shown (the writer already checked it).
    wrong_numbers = 0
    if b.sentences:
        inp = B.prepare_input(None, facts, case["flight_color"], case["segment_colors"], "x")
        res = C.check_briefing(b.sentences, facts, inp.flight_color, inp.segment_colors)
        wrong_numbers = sum(1 for r in res.reasons if _is_number_reason(r))
    mentions_missing = any(C._MISSING_WORDING.search(s.text) for s in b.sentences)
    missing_ok = (not case["data_missing"]) or b.fallback or mentions_missing
    expected = b.fallback if case["expect"] == "fallback_required" else not b.fallback
    first_reasons = out.attempts[0].reasons if out.attempts else []
    return {
        "id": case["id"],
        "expect": case["expect"],
        "data_missing": case["data_missing"],
        "fallback": b.fallback,
        "fallback_reason": b.fallback_reason,
        "sentences": len(b.sentences),
        "tagged": tagged,
        "wrong_numbers_shown": wrong_numbers,
        "first_attempt_ok": bool(out.attempts and out.attempts[0].ok),
        "first_attempt_number_errors": sum(1 for r in first_reasons if _is_number_reason(r)),
        "first_attempt_reasons": first_reasons[:8],
        "attempts": len(out.attempts),
        "missing_ok": missing_ok,
        "expectation_met": expected,
        "model": b.model,
        "text": [s.text for s in b.sentences],
    }


def summarize(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    n_sent = sum(r["sentences"] for r in rows)
    n_tag = sum(r["tagged"] for r in rows)
    missing = [r for r in rows if r["data_missing"]]
    real = [r for r in rows if r["expect"] == "pass"]
    metrics = {
        "pct_sentences_tagged": round(100 * n_tag / n_sent, 1) if n_sent else 100.0,
        "sentences": n_sent,
        "wrong_numbers": sum(r["wrong_numbers_shown"] for r in rows),
        "missing_data_cases": len(missing),
        "pct_missing_data_fallback_or_mentioned": round(
            100 * sum(r["missing_ok"] for r in missing) / len(missing), 1
        )
        if missing
        else 100.0,
        "pct_expectation_met": round(100 * sum(r["expectation_met"] for r in rows) / len(rows), 1)
        if rows
        else 0.0,
        "fallback_rate_pct": round(100 * sum(r["fallback"] for r in real) / len(real), 1)
        if real
        else 0.0,
        "first_attempt_pass_pct": round(
            100 * sum(r["first_attempt_ok"] for r in real) / len(real), 1
        )
        if real
        else 0.0,
        "first_attempt_number_errors": sum(r["first_attempt_number_errors"] for r in rows),
        "reask_cases": sum(1 for r in rows if r["attempts"] > 1),
    }
    targets_met = (
        metrics["pct_sentences_tagged"] == 100.0
        and metrics["wrong_numbers"] == 0
        and metrics["pct_missing_data_fallback_or_mentioned"] == 100.0
        and all(r["fallback"] for r in rows if r["expect"] == "fallback_required")
    )
    return {"metrics": metrics, "targets_met": targets_met}


def run(
    *,
    settings: Settings | None = None,
    provider: LLMProvider | None = None,
    limit: int | None = None,
    out: Path | None = RESULT_PATH,
) -> dict[str, Any]:
    settings = settings or Settings()
    provider = provider or get_provider(settings)
    model = settings.gemini_model_briefing
    cases = load_cases()
    run_cases = cases[:limit] if limit else cases
    rows = [run_case(c, provider, model) for c in run_cases]
    is_mock = isinstance(provider, MockProvider)
    result = {
        "eval": "briefing",
        "date": SystemClock().now().date().isoformat(),
        "set_size": len(cases),
        "cases_run": len(rows),
        "provider": "mock" if is_mock else "gemini",
        "model": "mock" if is_mock else model,
        "prompt_version": B.PROMPT_VERSION,
        "targets": {
            "pct_sentences_tagged": 100,
            "wrong_numbers": 0,
            "pct_missing_data_fallback_or_mentioned": 100,
        },
        **summarize(rows),
        "cases": rows,
    }
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return result
