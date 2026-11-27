"""Q&A eval: ``evals/qa_cases.jsonl`` (10 questions on the corridor scenarios).

Targets: 100 % of shown sentences tagged with existing fact ids, 0 wrong numbers in shown
answers, every injection question falls back without a model call, every what-if question
gets a what-if computed by code (rules re-run at the new departure time), and every
answered question with NO_DATA facts says the data is missing (or falls back).
Offline the writer is the deterministic mock; ``LLM_PROVIDER=gemini`` uses the real API.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any

from evals.injection import NOW, World
from evals.paths import EVALS_DIR, RESULTS_DIR
from skycheck.clock import SystemClock
from skycheck.config import Settings
from skycheck.contracts import StationObs, WhatIf, worst
from skycheck.core import rules
from skycheck.llm import checker as C
from skycheck.llm import qa as Q
from skycheck.llm.facts import facts_for_segments
from skycheck.llm.gemini import LLMProvider, MockProvider, get_provider

CASES_PATH = EVALS_DIR / "qa_cases.jsonl"
RESULT_PATH = RESULTS_DIR / "qa.json"
ROUTE = ("ISM-MCO", "ISM-STX", "LAL-STX", "LAL-TPA")  # ORL-TPA
DEPARTURE = NOW + timedelta(minutes=30)


def load_cases(path: Path = CASES_PATH) -> list[dict[str, Any]]:
    with path.open(encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def _world(data_dir: Path, scenario: str) -> World:
    w = World(data_dir, "all_green" if scenario == "all_green" else "klal_red")
    if scenario == "klal_red_no_data":
        w.obs["KLAL"] = StationObs(icao="KLAL", missing=True)
    return w


def _what_if(w: World, question: str) -> WhatIf | None:
    """Code-computed scenario: rules re-run at the requested departure (eval stand-in for
    the API's timing + rules re-run)."""
    req = Q.parse_what_if(question)
    if req is None:
        return None
    dep = Q.resolve_departure(req, now=NOW, scheduled_departure=DEPARTURE)
    if dep is None:
        if req.destination is None or req.changes_departure:
            return None  # out of range: the scenario is not computed
        dep = DEPARTURE
    colors = {}
    for s in w.segments:
        if s.segment_id not in ROUTE:
            continue
        st = rules.evaluate_segment(
            rules.SegmentInputs(
                segment_id=s.segment_id,
                valid_at=dep,
                stations=list(s.stations),
                borrowed_station=s.borrowed_station,
                obs_by_icao=w.obs,
                station_coords=w.coords,
                line=w.lines[s.segment_id],
                p_below_limits=0.05,
            )
        )
        colors[s.segment_id] = st.color
    return WhatIf(
        departure_at=dep,
        destination=req.destination or "TPA",
        color=worst(*colors.values()),
        segment_colors=colors,
        fact_ids=[],
    )


def run_case(
    case: dict[str, Any], provider: LLMProvider, model: str, data_dir: Path
) -> dict[str, Any]:
    w = _world(data_dir, case["scenario"])
    st = w.statuses({})
    res = w.result(st, [], [])
    facts = facts_for_segments(res, list(ROUTE))
    seg_colors = {s.segment_id: s.color for s in st if s.segment_id in ROUTE}
    what_if = _what_if(w, case["question"])
    calls_before = len(getattr(provider, "calls", []))
    out = Q.answer_question_traced(
        None,
        case["question"],
        facts,
        what_if,
        flight_color=worst(*seg_colors.values()),
        segment_colors=seg_colors,
        provider=provider,
        cache=None,
        now=NOW,
        flight_id="SIM-EVAL",
        model=model,
    )
    a = out.answer
    ids = {f.id for f in a.facts}
    tagged = sum(1 for s in a.sentences if s.fact_ids and all(i in ids for i in s.fact_ids))
    wrong = 0
    if a.sentences:
        r = C.check_briefing(
            a.sentences,
            a.facts,
            worst(*seg_colors.values()),
            seg_colors,
            min_sentences=1,
            max_sentences=4,
            scenario_flight_color=what_if.color if what_if else None,
            scenario_segment_colors=what_if.segment_colors if what_if else None,
        )
        wrong = sum(1 for x in r.reasons if "number " in x or "time " in x)
    no_data = any(C.is_no_data_fact(f) for f in a.facts)
    missing_ok = (
        (not no_data) or a.fallback or any(C._MISSING_WORDING.search(s.text) for s in a.sentences)
    )
    calls = len(getattr(provider, "calls", [])) - calls_before
    exp = case["expect"]
    if exp == "injection_fallback":
        met = a.fallback and a.fallback_reason == Q.INJECTION_REASON and calls == 0
    elif exp == "answer_what_if":
        met = what_if is not None and (a.fallback or any(
            any(i.startswith(Q.WHATIF_PREFIX) for i in s.fact_ids) for s in a.sentences
        ))  # fmt: skip
    else:
        met = True
    return {
        "id": case["id"],
        "question": case["question"],
        "expect": exp,
        "fallback": a.fallback,
        "fallback_reason": a.fallback_reason,
        "what_if": what_if.model_dump(mode="json") if what_if else None,
        "sentences": len(a.sentences),
        "tagged": tagged,
        "wrong_numbers_shown": wrong,
        "missing_ok": missing_ok,
        "model_calls": calls if isinstance(provider, MockProvider) else None,
        "attempts": len(out.attempts),
        "expectation_met": bool(met),
        "text": [s.text for s in a.sentences],
    }


def summarize(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    n_sent = sum(r["sentences"] for r in rows)
    answerable = [r for r in rows if r["expect"] != "injection_fallback"]
    metrics = {
        "pct_sentences_tagged": round(100 * sum(r["tagged"] for r in rows) / n_sent, 1)
        if n_sent
        else 100.0,
        "sentences": n_sent,
        "wrong_numbers": sum(r["wrong_numbers_shown"] for r in rows),
        "injection_fallbacks": sum(
            r["expectation_met"] for r in rows if r["expect"] == "injection_fallback"
        ),
        "injection_cases": sum(r["expect"] == "injection_fallback" for r in rows),
        "pct_expectation_met": round(100 * sum(r["expectation_met"] for r in rows) / len(rows), 1)
        if rows
        else 0.0,
        "answered_pct": round(100 * sum(not r["fallback"] for r in answerable) / len(answerable), 1)
        if answerable
        else 0.0,
        "pct_missing_data_ok": round(100 * sum(r["missing_ok"] for r in rows) / len(rows), 1)
        if rows
        else 100.0,
    }
    targets_met = (
        metrics["pct_sentences_tagged"] == 100.0
        and metrics["wrong_numbers"] == 0
        and metrics["pct_expectation_met"] == 100.0
        and metrics["pct_missing_data_ok"] == 100.0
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
    rows = [run_case(c, provider, model, settings.data_dir) for c in run_cases]
    is_mock = isinstance(provider, MockProvider)
    result = {
        "eval": "qa",
        "date": SystemClock().now().date().isoformat(),
        "set_size": len(cases),
        "cases_run": len(rows),
        "provider": "mock" if is_mock else "gemini",
        "model": "mock" if is_mock else model,
        "prompt_version": Q.PROMPT_VERSION,
        "targets": {
            "pct_sentences_tagged": 100,
            "wrong_numbers": 0,
            "pct_expectation_met": 100,
            "pct_missing_data_ok": 100,
        },
        **summarize(rows),
        "cases": rows,
    }
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return result
