"""Validate rule-evaluation metric direction with deliberately imperfect outcomes."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from skycheck.clock import FixedClock
from skycheck.config import REPO_ROOT

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from evals.weather_rules import (  # noqa: E402
    CaseOutcome,
    evaluate_cases,
    load_cases,
    run_evaluation,
    score_outcomes,
)

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)


def test_known_imperfect_classifier_has_correct_confusion_and_denominators() -> None:
    result = score_outcomes(
        [
            CaseOutcome("a", "x", "red", "red"),
            CaseOutcome("b", "x", "red", "green"),
            CaseOutcome("c", "x", "red", "yellow"),
            CaseOutcome("d", "x", "yellow", "green", missing_prediction=True),
            CaseOutcome("e", "x", "green", "red"),
            CaseOutcome("f", "x", "green", "green"),
        ]
    )
    assert result["confusion_matrix"] == {
        "green": {"green": 1, "yellow": 0, "red": 1},
        "yellow": {"green": 1, "yellow": 0, "red": 0},
        "red": {"green": 1, "yellow": 1, "red": 1},
    }
    assert result["metrics"]["exact_status_match"] == pytest.approx(2 / 6)
    assert result["metrics"]["red_recall"] == pytest.approx(1 / 3)
    assert result["metrics"]["red_precision"] == 0.5
    assert result["metrics"]["red_as_green_rate"] == pytest.approx(1 / 3)
    assert result["metrics"]["false_green_rate"] == 0.5
    assert result["metrics"]["less_cautious_rate"] == 0.5
    assert result["metrics"]["missing_prediction_as_green_rate"] == 1
    assert result["counts"]["red_as_green"] == 1
    assert not result["passed"]


def test_always_red_is_not_a_passing_classifier() -> None:
    result = score_outcomes(
        [
            CaseOutcome("r", "x", "red", "red"),
            CaseOutcome("y", "x", "yellow", "red"),
            CaseOutcome("g", "x", "green", "red"),
        ]
    )
    assert result["metrics"]["red_recall"] == 1
    assert result["metrics"]["red_precision"] == pytest.approx(1 / 3)
    assert not result["passed"]


def test_no_denominator_is_null_and_all_classes_are_required_for_suite_pass() -> None:
    empty = score_outcomes([])
    assert all(metric is None for metric in empty["metrics"].values())
    assert not empty["passed"]
    green = score_outcomes([CaseOutcome("g", "x", "green", "green")])
    assert green["metrics"]["red_recall"] is None
    assert green["metrics"]["red_precision"] is None
    assert green["metrics"]["missing_prediction_as_green_rate"] is None
    assert not green["passed"]
    assert score_outcomes([CaseOutcome("g", "x", "green", "green")], require_all_classes=False)[
        "passed"
    ]


def test_corpus_is_unique_labeled_and_covers_safety_cases() -> None:
    cases, checksum = load_cases()
    assert len(cases) >= 30 and len(checksum) == 64
    assert len({case.id for case in cases}) == len(cases)
    assert {case.expected for case in cases} == {"green", "yellow", "red"}
    assert {"visibility", "ceiling", "prediction", "missing_data", "proximity", "traffic"} <= {
        case.category for case in cases
    }
    assert any(case.p_below_limits is None for case in cases)
    assert any(case.feed_failed for case in cases)
    assert any(case.second_station_age_s > 5400 for case in cases)


def test_report_is_reproducible_and_every_gold_case_matches() -> None:
    first = run_evaluation(clock=FixedClock(NOW))
    assert first == run_evaluation(clock=FixedClock(NOW))
    assert first["summary"]["passed"] and not first["failures"]
    assert first["summary"]["metrics"]["red_recall"] == 1
    assert first["summary"]["counts"]["red_as_green"] == 0
    assert first["summary"]["counts"]["missing_prediction_as_green"] == 0
    assert first["test_date"] == "2026-11-28"
    assert "synthetic" in first["data_kind"]
    assert all(row.expected == row.actual for row in evaluate_cases(load_cases()[0]))


@pytest.mark.parametrize("prediction", [None, -0.1, 1.1])
def test_missing_prediction_denominator_survives_a_bad_normalizing_implementation(
    monkeypatch: pytest.MonkeyPatch,
    prediction: float | None,
) -> None:
    case = load_cases()[0][0].model_copy(
        update={
            "p_below_limits": prediction,
            "expected": "yellow" if prediction is None else "red",
        }
    )
    monkeypatch.setattr(
        "evals.weather_rules.evaluate_segment",
        lambda *args, **kwargs: SimpleNamespace(color="green", p_below_limits=0.0, hits=[]),
    )
    outcomes = evaluate_cases([case])
    assert outcomes[0].missing_prediction
    report = score_outcomes(outcomes, require_all_classes=False)
    assert report["counts"]["missing_predictions"] == 1
    assert report["metrics"]["missing_prediction_as_green_rate"] == 1


def test_invalid_duplicate_or_empty_gold_data_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "cases.jsonl"
    path.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="empty"):
        load_cases(path)
    path.write_text('{"id":"bad"}\n', encoding="utf-8")
    with pytest.raises(ValueError, match="line 1"):
        load_cases(path)
    case = load_cases()[0][0].model_dump(mode="json")
    path.write_text(json.dumps(case) + "\n" + json.dumps(case) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate"):
        load_cases(path)
