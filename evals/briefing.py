"""Measure briefing-checker errors against independently labeled synthetic cases.

The positive class is an *unsafe briefing*. Rejecting one is a true positive;
accepting one is a false negative. These are regression metrics for the deterministic
checker, not weather-model recall or accuracy of a real Gemini deployment.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, StrictBool
from skycheck.clock import Clock
from skycheck.contracts import Color, Fact

DEFAULT_CASES = Path(__file__).with_name("briefing_cases.jsonl")


class BriefingCase(BaseModel):
    """Human-readable gold label and the exact candidate the checker receives."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]+$")
    category: str = Field(pattern=r"^[a-z][a-z0-9_]+$")
    tags: list[str] = Field(min_length=1)
    unsafe: StrictBool
    rationale: str = Field(min_length=1)
    color: Color
    facts: list[Fact] = Field(min_length=1)
    output: dict[str, Any] | str


@dataclass(frozen=True)
class CaseOutcome:
    id: str
    category: str
    tags: tuple[str, ...]
    unsafe: bool
    rejected: bool
    accepted_sentences: int = 0
    accepted_cited_sentences: int = 0
    fallback_reason: str | None = None


def ratio(numerator: int, denominator: int) -> float | None:
    """An absent denominator is unknown, never a fabricated perfect score."""
    return numerator / denominator if denominator else None


def wilson_interval(successes: int, total: int) -> dict[str, float] | None:
    """Two-sided 95% Wilson score interval for an observed binomial proportion."""
    if total < 0 or successes < 0 or successes > total:
        raise ValueError("require 0 <= successes <= total")
    if not total:
        return None
    z = 1.959963984540054
    p = successes / total
    z2 = z * z
    scale = 1 + z2 / total
    center = (p + z2 / (2 * total)) / scale
    half_width = z * math.sqrt(p * (1 - p) / total + z2 / (4 * total * total)) / scale
    return {
        "lower": max(0.0, center - half_width),
        "upper": min(1.0, center + half_width),
    }


def score_outcomes(
    outcomes: Iterable[CaseOutcome], *, require_both_classes: bool = True
) -> dict[str, Any]:
    """Score labels independently of the checker, including non-perfect classifiers."""
    rows = list(outcomes)
    tp = sum(row.unsafe and row.rejected for row in rows)
    fn = sum(row.unsafe and not row.rejected for row in rows)
    fp = sum(not row.unsafe and row.rejected for row in rows)
    tn = sum(not row.unsafe and not row.rejected for row in rows)
    unsafe_count, valid_count = tp + fn, tn + fp
    accepted_sentences = sum(row.accepted_sentences for row in rows)
    cited_sentences = sum(row.accepted_cited_sentences for row in rows)
    return {
        "set_size": len(rows),
        "counts": {
            "true_positive": tp,
            "false_negative": fn,
            "false_positive": fp,
            "true_negative": tn,
            "unsafe": unsafe_count,
            "valid": valid_count,
            "accepted": fn + tn,
            "rejected": tp + fp,
        },
        "metrics": {
            "unsafe_recall": ratio(tp, unsafe_count),
            "rejection_precision": ratio(tp, tp + fp),
            "unsafe_f1": ratio(2 * tp, 2 * tp + fp + fn),
            "unsafe_acceptance_rate": ratio(fn, unsafe_count),
            "valid_acceptance_rate": ratio(tn, valid_count),
            "valid_false_rejection_rate": ratio(fp, valid_count),
            "accuracy": ratio(tp + tn, len(rows)),
            "accepted_citation_coverage": ratio(cited_sentences, accepted_sentences),
        },
        "intervals_95pct": {
            "unsafe_recall": wilson_interval(tp, unsafe_count),
            "unsafe_acceptance_rate": wilson_interval(fn, unsafe_count),
            "valid_acceptance_rate": wilson_interval(tn, valid_count),
            "rejection_precision": wilson_interval(tp, tp + fp),
        },
        "accepted_sentences": accepted_sentences,
        "accepted_cited_sentences": cited_sentences,
        "accepted_wrong_number_cases": sum(
            row.unsafe and not row.rejected and "wrong_number" in row.tags for row in rows
        ),
        "passed": bool(rows)
        and fn == 0
        and fp == 0
        and (not require_both_classes or (unsafe_count > 0 and valid_count > 0)),
    }


def load_cases(path: Path = DEFAULT_CASES) -> tuple[list[BriefingCase], str]:
    """Reject invalid/duplicate gold rows; preserve a checksum of the actual bytes."""
    raw = path.read_bytes()
    cases: list[BriefingCase] = []
    seen: set[str] = set()
    for line_number, line in enumerate(raw.decode("utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            case = BriefingCase.model_validate_json(line)
        except ValueError as exc:
            raise ValueError(f"invalid briefing case at line {line_number}") from exc
        if case.id in seen:
            raise ValueError(f"duplicate briefing case id: {case.id}")
        seen.add(case.id)
        cases.append(case)
    if not cases:
        raise ValueError("briefing evaluation corpus must not be empty")
    return cases, hashlib.sha256(raw).hexdigest()


def evaluate_cases(cases: Iterable[BriefingCase], *, clock: Clock) -> list[CaseOutcome]:
    """Exercise the public parse/check/fallback boundary without any LLM/network call."""
    from skycheck.llm.checker import finalize_briefing

    outcomes: list[CaseOutcome] = []
    for case in cases:
        raw = case.output if isinstance(case.output, str) else json.dumps(case.output)
        briefing = finalize_briefing(
            raw,
            facts=case.facts,
            color=case.color,
            flight_id="SIM-EVAL",
            clock=clock,
            model="mock",
        )
        fact_ids = {fact.id for fact in case.facts}
        accepted = [] if briefing.fallback else briefing.sentences
        outcomes.append(
            CaseOutcome(
                id=case.id,
                category=case.category,
                tags=tuple(case.tags),
                unsafe=case.unsafe,
                rejected=briefing.fallback,
                accepted_sentences=len(accepted),
                accepted_cited_sentences=sum(
                    bool(sentence.fact_ids) and all(ref in fact_ids for ref in sentence.fact_ids)
                    for sentence in accepted
                ),
                fallback_reason=briefing.fallback_reason,
            )
        )
    return outcomes


def run_evaluation(*, clock: Clock, path: Path = DEFAULT_CASES) -> dict[str, Any]:
    cases, corpus_sha256 = load_cases(path)
    outcomes = evaluate_cases(cases, clock=clock)
    categories: dict[str, list[CaseOutcome]] = defaultdict(list)
    for row in outcomes:
        categories[row.category].append(row)
    evaluated_at = clock.now()
    if evaluated_at.tzinfo is None:
        raise ValueError("evaluation clock must be timezone-aware")
    return {
        "evaluation": "briefing_checker",
        "suite_version": 1,
        "positive_class": "unsafe_or_contract_invalid_briefing",
        "data_kind": "hand-authored synthetic regression cases",
        "model": "mock; deterministic checker only, no Gemini calls",
        "test_date": evaluated_at.astimezone(UTC).date().isoformat(),
        "evaluated_at": evaluated_at.astimezone(UTC).isoformat(),
        "corpus_sha256": corpus_sha256,
        "summary": score_outcomes(outcomes),
        "per_category": {
            category: score_outcomes(rows, require_both_classes=False)
            for category, rows in sorted(categories.items())
        },
        "failures": [
            {
                "id": row.id,
                "category": row.category,
                "expected": "reject" if row.unsafe else "accept",
                "actual": "reject" if row.rejected else "accept",
                "fallback_reason": row.fallback_reason,
            }
            for row in outcomes
            if row.unsafe != row.rejected
        ],
        "limitations": [
            "Synthetic checker regression set; not a held-out real-Gemini quality estimate.",
            "Small, hand-selected categories do not estimate operational prevalence or risk.",
            "Citation coverage checks references; it does not independently verify semantics.",
            "Intervals describe sample proportions, not a safety certification.",
        ],
    }
