"""Independent metrics checks include deliberately wrong and degenerate classifiers."""

from __future__ import annotations

import json
import math
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from models.weather.metrics import binary_metrics, wilson_interval


def test_known_imperfect_forecasts_have_correct_matrix_and_probability_metrics() -> None:
    report = binary_metrics([0, 1, 0, 1], [0.1, 0.2, 0.8, 0.9], threshold=0.3)
    assert report["counts"] == {
        "true_positive": 1,
        "false_negative": 1,
        "false_positive": 1,
        "true_negative": 1,
        "positive": 2,
        "negative": 2,
        "predicted_positive": 2,
        "predicted_negative": 2,
    }
    for name in (
        "recall",
        "precision",
        "f1",
        "missed_danger_rate",
        "false_alarm_rate",
        "false_discovery_rate",
        "specificity",
        "accuracy",
    ):
        assert report["metrics"][name] == 0.5
    assert report["metrics"]["brier_score"] == pytest.approx(0.325)
    assert report["metrics"]["expected_calibration_error"] == pytest.approx(0.45)
    assert report["set_size"] == 4
    assert report["positive_class"] == "known_below_limits_weather"
    assert report["decision_rule"] == "probability > threshold"


def test_reject_all_is_not_a_perfect_classifier() -> None:
    report = binary_metrics([0, 0, 0, 1], [1.0, 1.0, 1.0, 1.0], threshold=0.3)
    metrics = report["metrics"]
    assert metrics["recall"] == 1
    assert metrics["precision"] == 0.25
    assert metrics["false_alarm_rate"] == 1
    assert metrics["false_discovery_rate"] == 0.75
    assert metrics["accuracy"] == 0.25
    assert metrics["brier_score"] == 0.75


def test_all_clear_misses_all_danger_without_hiding_the_denominator() -> None:
    report = binary_metrics([0, 0, 1, 1], [0.0, 0.0, 0.0, 0.0], threshold=0.3)
    assert report["metrics"]["recall"] == 0
    assert report["metrics"]["missed_danger_rate"] == 1
    assert report["metrics"]["precision"] is None
    assert report["metrics"]["f1"] == 0
    assert report["counts"]["positive"] == 2


def test_false_alarm_and_false_discovery_are_distinct() -> None:
    report = binary_metrics([1, 1, 0, 0, 0, 0], [0.9, 0.8, 0.9, 0.8, 0.7, 0.1], threshold=0.3)
    assert report["counts"]["false_positive"] == 3
    assert report["metrics"]["false_alarm_rate"] == 0.75
    assert report["metrics"]["false_discovery_rate"] == 0.6


def test_decision_boundary_matches_strict_core_comparison() -> None:
    scores = [math.nextafter(0.3, -math.inf), 0.3, math.nextafter(0.3, math.inf)]
    report = binary_metrics([1, 1, 1], scores, threshold=0.3)
    assert report["counts"]["true_positive"] == 1
    assert report["counts"]["false_negative"] == 2


def test_empty_metrics_are_null_and_empty_bins_are_unknown() -> None:
    report = binary_metrics([], [], threshold=0.3)
    assert report["set_size"] == 0
    assert all(value == 0 for value in report["counts"].values())
    assert all(value is None for value in report["metrics"].values())
    assert all(value is None for value in report["intervals_95pct"].values())
    assert len(report["reliability_bins"]) == 10
    assert all(
        b["count"] == 0 and b["event_rate"] is None and b["mean_probability"] is None
        for b in report["reliability_bins"]
    )
    json.dumps(report, allow_nan=False)


def test_single_class_metrics_keep_missing_denominators_null() -> None:
    negatives = binary_metrics([0, 0], [0.1, 0.9], threshold=0.3)["metrics"]
    assert negatives["recall"] is None
    assert negatives["missed_danger_rate"] is None
    assert negatives["precision"] == 0
    positives = binary_metrics([1, 1], [0.1, 0.9], threshold=0.3)["metrics"]
    assert positives["false_alarm_rate"] is None
    assert positives["specificity"] is None
    assert positives["recall"] == 0.5


def test_perfect_probabilities_have_zero_brier_and_calibration_error() -> None:
    report = binary_metrics([0, 1], [0.0, 1.0], threshold=0.3)
    assert report["metrics"]["brier_score"] == 0
    assert report["metrics"]["expected_calibration_error"] == 0
    bins = report["reliability_bins"]
    assert bins[0]["count"] == 1 and bins[0]["mean_probability"] == 0
    assert bins[-1]["count"] == 1 and bins[-1]["mean_probability"] == 1
    assert bins[-1]["upper"] == 1 and bins[-1]["upper_inclusive"]


def test_confidently_wrong_probabilities_have_maximum_brier() -> None:
    metrics = binary_metrics([1, 0], [0.0, 1.0], threshold=0.3)["metrics"]
    assert metrics["brier_score"] == 1
    assert metrics["expected_calibration_error"] == 1
    assert metrics["recall"] == 0 and metrics["false_alarm_rate"] == 1


def test_reliability_bins_include_boundaries_once_and_preserve_counts() -> None:
    scores = [0.0, 0.1, math.nextafter(0.3, -math.inf), 0.3, 0.9, 1.0]
    report = binary_metrics([0, 0, 0, 1, 1, 1], scores, threshold=0.3)
    bins = report["reliability_bins"]
    assert sum(b["count"] for b in bins) == len(scores)
    assert [b["count"] for b in bins] == [1, 1, 1, 1, 0, 0, 0, 0, 0, 2]
    assert bins[2]["event_rate"] == 0
    assert bins[3]["event_rate"] == 1
    assert bins[9]["mean_probability"] == 0.95


def test_calibration_uses_bin_weight_not_mean_of_nonempty_bin_errors() -> None:
    report = binary_metrics([0, 0, 0, 0], [0.1, 0.1, 0.1, 0.9], threshold=0.3)
    assert report["metrics"]["expected_calibration_error"] == pytest.approx(0.3)
    assert report["metrics"]["brier_score"] == pytest.approx(0.21)


def test_empirical_climatology_can_be_calibrated_but_have_zero_recall() -> None:
    metrics = binary_metrics([0, 0, 0, 1], [0.25] * 4, threshold=0.3)["metrics"]
    assert metrics["expected_calibration_error"] == 0
    assert metrics["brier_score"] == 0.1875
    assert metrics["recall"] == 0


@pytest.mark.parametrize(
    "bad", [math.nan, math.inf, -math.inf, -0.01, 1.01, True, "0.3", None, 10**400]
)
def test_invalid_probabilities_and_thresholds_fail_explicitly(bad: Any) -> None:
    with pytest.raises(ValueError):
        binary_metrics([0], [bad], threshold=0.3)
    with pytest.raises(ValueError):
        binary_metrics([0], [0.1], threshold=bad)


@pytest.mark.parametrize("bad", [-1, 2, 0.5, 0.0, 1.0, True, False, "1", None, math.nan])
def test_invalid_or_coerced_ground_truth_is_rejected(bad: Any) -> None:
    with pytest.raises(ValueError):
        binary_metrics([bad], [0.1], threshold=0.3)


def test_length_mismatch_is_not_silently_truncated() -> None:
    with pytest.raises(ValueError, match="identical lengths"):
        binary_metrics([0, 1], [0.1], threshold=0.3)
    with pytest.raises(ValueError, match="identical lengths"):
        binary_metrics([], [0.1], threshold=0.3)


@pytest.mark.parametrize("threshold", [0.0, 1.0])
def test_extreme_valid_thresholds_are_scored_strictly(threshold: float) -> None:
    report = binary_metrics([0, 1], [0.0, 1.0], threshold=threshold)
    assert report["counts"]["predicted_positive"] == (1 if threshold == 0 else 0)


def test_wilson_known_values_and_zero_misses_still_show_uncertainty() -> None:
    middle = wilson_interval(5, 10)
    assert middle is not None
    assert middle["lower"] == pytest.approx(0.236593, abs=1e-6)
    assert middle["upper"] == pytest.approx(0.763407, abs=1e-6)
    no_misses = wilson_interval(0, 10)
    assert no_misses is not None and no_misses["upper"] == pytest.approx(0.277533, abs=1e-6)
    assert wilson_interval(0, 0) is None


@pytest.mark.parametrize("successes,total", [(-1, 2), (3, 2), (0, -1), (0.5, 2), (True, 2)])
def test_invalid_wilson_counts_are_rejected(successes: Any, total: Any) -> None:
    with pytest.raises(ValueError):
        wilson_interval(successes, total)


@given(st.lists(st.tuples(st.integers(0, 1), st.floats(0, 1, allow_nan=False)), max_size=100))
def test_permutation_does_not_change_metrics(rows: list[tuple[int, float]]) -> None:
    original = binary_metrics([r[0] for r in rows], [r[1] for r in rows], threshold=0.3)
    reverse = binary_metrics(
        [r[0] for r in reversed(rows)], [r[1] for r in reversed(rows)], threshold=0.3
    )
    assert original == reverse


@given(
    st.lists(
        st.tuples(st.integers(0, 1), st.floats(0, 1, allow_nan=False)), min_size=1, max_size=100
    )
)
def test_counts_rates_and_denominators_are_consistent(rows: list[tuple[int, float]]) -> None:
    report = binary_metrics([r[0] for r in rows], [r[1] for r in rows], threshold=0.3)
    counts, metrics = report["counts"], report["metrics"]
    assert counts["positive"] + counts["negative"] == len(rows)
    assert counts["predicted_positive"] + counts["predicted_negative"] == len(rows)
    if metrics["recall"] is not None:
        assert metrics["recall"] + metrics["missed_danger_rate"] == pytest.approx(1)
    if metrics["specificity"] is not None:
        assert metrics["specificity"] + metrics["false_alarm_rate"] == pytest.approx(1)
    assert all(value is None or 0 <= value <= 1 for value in metrics.values())
    json.dumps(report, allow_nan=False)


def test_metrics_do_not_mutate_input_lists() -> None:
    labels, probabilities = [0, 1], [0.1, 0.9]
    binary_metrics(labels, probabilities, threshold=0.3)
    assert labels == [0, 1] and probabilities == [0.1, 0.9]
