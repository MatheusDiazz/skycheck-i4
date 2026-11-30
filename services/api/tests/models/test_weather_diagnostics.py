"""Paired misses distinguish net deficits, hazard onset and persistent danger."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from models.weather.dataset import ForecastExample
from models.weather.diagnose import miss_diagnostics, verify_forecast_metrics
from models.weather.metrics import binary_metrics


def row(label: int, persistence: int, lead: int = 60) -> ForecastExample:
    at = datetime(2024, 7, 1, tzinfo=UTC)
    return ForecastExample(
        "KLAL",
        at,
        at + timedelta(minutes=lead),
        at + timedelta(minutes=lead),
        (),
        label,
        persistence,
        "thunderstorm" if label else "none",
        at,
    )


def test_net_difference_does_not_hide_paired_wins_and_losses() -> None:
    rows = [row(1, 1), row(1, 1), row(1, 0), row(1, 0), row(0, 0), row(0, 1), row(1, 1, 0)]
    result = miss_diagnostics(rows, [0.9, 0.2, 0.7, 0.1, 0.3, 0.8, 0.9])
    overall = result["future_overall"]
    assert overall["rows"] == 6 and overall["dangerous"] == 4
    assert overall["model_recall"] == overall["persistence_recall"] == 0.5
    assert overall["model_only"] == overall["persistence_only"] == 1
    assert overall["current_danger_or_model_caught"] == 3
    assert overall["model_false_alarm_rate"] == 0.5
    onset = result["transition:currently_not_dangerous"]
    assert onset["model_recall"] == 0.5 and onset["persistence_recall"] == 0
    assert result["cause:none"]["model_recall"] is None


@pytest.mark.parametrize("values", [[0.5], [0.5, float("nan")], [0.5, 1.1]])
def test_invalid_probability_evidence_cannot_be_audited_as_valid(values: list[float]) -> None:
    with pytest.raises(ValueError):
        miss_diagnostics([row(1, 1), row(0, 0)], values)


def test_persistence_drift_cannot_hide_behind_identical_targets_and_model_scores() -> None:
    rows = [row(1, 1), row(0, 0)]
    probabilities = [0.9, 0.1]
    saved = {
        "model": binary_metrics([1, 0], probabilities, threshold=0.3),
        "persistence": binary_metrics([1, 0], [1, 0], threshold=0.3),
    }
    verify_forecast_metrics(rows, probabilities, saved)
    with pytest.raises(ValueError, match="persistence"):
        verify_forecast_metrics(
            [replace(item, persistence=1 - item.persistence) for item in rows], probabilities, saved
        )
