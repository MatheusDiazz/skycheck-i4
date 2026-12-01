"""Offline M2 rule regression metrics; these are not ML forecast-accuracy scores.

Run from the repository root:
    uv run --project services/api python -m evals.weather_rules
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat
from skycheck.clock import Clock, SystemClock
from skycheck.contracts import SEVERITY, Color, RuleHit, SegmentInfo, StationObs
from skycheck.core import thresholds as th
from skycheck.core.rules import evaluate_segment

COLORS: tuple[Color, ...] = ("green", "yellow", "red")
DEFAULT_CASES = Path(__file__).with_name("weather_rules_cases.jsonl")
FIXTURE_AT = datetime(2026, 11, 26, 8, 0, tzinfo=UTC)


class WeatherRuleCase(BaseModel):
    """Independent expected status plus controlled synthetic inputs in stated units."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]+$")
    category: str = Field(min_length=1)
    rationale: str = Field(min_length=1)
    expected: Color
    visibility_mi: FiniteFloat | None = 10
    ceiling_ft: int | None = 4000
    age_s: FiniteFloat | None = 300
    second_station_age_s: FiniteFloat = 300
    p_below_limits: FiniteFloat | None = 0.1
    thunderstorm_distance_mi: FiniteFloat | None = None
    hazards_checked: bool = True
    traffic_color: Color = "green"
    feed_failed: bool = False
    station_missing: bool = False
    sky_reported: bool = True
    present_weather: list[str] = Field(default_factory=list)


@dataclass(frozen=True)
class CaseOutcome:
    id: str
    category: str
    expected: Color
    actual: Color
    missing_prediction: bool = False
    rule_ids: tuple[str, ...] = ()


def ratio(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def score_outcomes(
    outcomes: Iterable[CaseOutcome], *, require_all_classes: bool = True
) -> dict[str, Any]:
    rows = list(outcomes)
    matrix = {expected: dict.fromkeys(COLORS, 0) for expected in COLORS}
    for row in rows:
        if row.expected not in COLORS or row.actual not in COLORS:
            raise ValueError("outcome statuses must be green, yellow or red")
        matrix[row.expected][row.actual] += 1
    red_total = sum(row.expected == "red" for row in rows)
    predicted_red = sum(row.actual == "red" for row in rows)
    correct_red = matrix["red"]["red"]
    exact = sum(row.actual == row.expected for row in rows)
    non_green = sum(row.expected != "green" for row in rows)
    false_green = sum(row.expected != "green" and row.actual == "green" for row in rows)
    missing_predictions = sum(row.missing_prediction for row in rows)
    missing_prediction_green = sum(row.missing_prediction and row.actual == "green" for row in rows)
    undercalls = sum(SEVERITY[row.actual] < SEVERITY[row.expected] for row in rows)
    return {
        "set_size": len(rows),
        "confusion_matrix": matrix,
        "counts": {
            "exact_matches": exact,
            "expected_red": red_total,
            "predicted_red": predicted_red,
            "correct_red": correct_red,
            "red_as_green": matrix["red"]["green"],
            "false_green": false_green,
            "less_cautious_than_expected": undercalls,
            "missing_predictions": missing_predictions,
            "missing_prediction_as_green": missing_prediction_green,
        },
        "metrics": {
            "exact_status_match": ratio(exact, len(rows)),
            "red_recall": ratio(correct_red, red_total),
            "red_precision": ratio(correct_red, predicted_red),
            "red_as_green_rate": ratio(matrix["red"]["green"], red_total),
            "false_green_rate": ratio(false_green, non_green),
            "less_cautious_rate": ratio(undercalls, len(rows)),
            "missing_prediction_as_green_rate": ratio(
                missing_prediction_green, missing_predictions
            ),
        },
        "passed": bool(rows)
        and exact == len(rows)
        and (not require_all_classes or {row.expected for row in rows} == set(COLORS)),
    }


def load_cases(path: Path = DEFAULT_CASES) -> tuple[list[WeatherRuleCase], str]:
    raw = path.read_bytes()
    cases: list[WeatherRuleCase] = []
    seen: set[str] = set()
    for line_number, line in enumerate(raw.decode("utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            case = WeatherRuleCase.model_validate_json(line)
        except ValueError as error:
            raise ValueError(f"invalid weather-rule case at line {line_number}") from error
        if case.id in seen:
            raise ValueError(f"duplicate weather-rule case id: {case.id}")
        seen.add(case.id)
        cases.append(case)
    if not cases:
        raise ValueError("weather-rule corpus must not be empty")
    return cases, hashlib.sha256(raw).hexdigest()


def evaluate_cases(cases: Iterable[WeatherRuleCase]) -> list[CaseOutcome]:
    outcomes: list[CaseOutcome] = []
    segment = SegmentInfo(segment_id="LAL-STX", stations=["KLAL", "KGIF"], borrowed_station=True)
    for case in cases:
        observation_age = case.age_s if case.age_s is not None else 300
        observations = [
            StationObs(
                icao="KLAL",
                missing=case.station_missing,
                observed_at=FIXTURE_AT - timedelta(seconds=observation_age),
                age_s=case.age_s,
                visibility_mi=case.visibility_mi,
                ceiling_ft=case.ceiling_ft,
                sky_reported=case.sky_reported,
                present_weather=case.present_weather,
            ),
            StationObs(
                icao="KGIF",
                missing=False,
                observed_at=FIXTURE_AT - timedelta(seconds=case.second_station_age_s),
                age_s=case.second_station_age_s,
                visibility_mi=10,
                ceiling_ft=4000,
                sky_reported=True,
            ),
        ]
        freshness = (
            [
                RuleHit(
                    rule_id="NO_DATA",
                    color="red",
                    message="Synthetic feed failure",
                    threshold_source=th.SPEC,
                )
            ]
            if case.feed_failed
            else []
        )
        result = evaluate_segment(
            segment,
            observations,
            valid_at=FIXTURE_AT,
            p_below_limits=case.p_below_limits,
            thunderstorm_distance_mi=case.thunderstorm_distance_mi,
            hazards_checked=case.hazards_checked,
            traffic_color=case.traffic_color,
            freshness_hits=freshness,
        )
        outcomes.append(
            CaseOutcome(
                id=case.id,
                category=case.category,
                expected=case.expected,
                actual=result.color,
                # The denominator is gold INPUT evidence, never a normalized
                # output that the implementation under test could get wrong.
                missing_prediction=(
                    case.p_below_limits is None or not 0 <= case.p_below_limits <= 1
                ),
                rule_ids=tuple(sorted({hit.rule_id for hit in result.hits})),
            )
        )
    return outcomes


def run_evaluation(*, clock: Clock, path: Path = DEFAULT_CASES) -> dict[str, Any]:
    cases, checksum = load_cases(path)
    outcomes = evaluate_cases(cases)
    categories: dict[str, list[CaseOutcome]] = defaultdict(list)
    for row in outcomes:
        categories[row.category].append(row)
    at = clock.now()
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("evaluation clock must be timezone-aware")
    at = at.astimezone(UTC)
    return {
        "evaluation": "M2 deterministic weather rules",
        "suite_version": 1,
        "data_kind": "hand-authored synthetic rule-regression cases",
        "test_date": at.date().isoformat(),
        "evaluated_at": at.isoformat(),
        "corpus_sha256": checksum,
        "fixture_time": FIXTURE_AT.isoformat(),
        "confusion_matrix_axes": {"rows": "expected status", "columns": "actual status"},
        "summary": score_outcomes(outcomes),
        "per_category": {
            category: score_outcomes(rows, require_all_classes=False)
            for category, rows in sorted(categories.items())
        },
        "failures": [
            {
                "id": row.id,
                "expected": row.expected,
                "actual": row.actual,
                "rule_ids": list(row.rule_ids),
            }
            for row in outcomes
            if row.expected != row.actual
        ],
        "limitations": [
            "Synthetic labels test policy implementation, not future weather prediction.",
            "No model was trained and no inference/forecast-accuracy claim is made.",
            "Cases do not estimate real-world weather prevalence or operational aviation safety.",
            "M5 still needs time-split historical tests against persistence and climatology.",
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    parser.add_argument(
        "--output", type=Path, default=Path(__file__).with_name("results") / "weather_rules.json"
    )
    args = parser.parse_args(argv)
    try:
        report = run_evaluation(clock=SystemClock(), path=args.cases)
    except (ValueError, OSError) as error:
        parser.error(str(error))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({"report": str(args.output), **report["summary"]}, indent=2, sort_keys=True))
    return 0 if report["summary"]["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
