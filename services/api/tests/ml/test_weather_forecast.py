"""Forecast ETA integration: model evidence may raise, never lower, core severity."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from skycheck.contracts import Fact, RuleHit, SegmentInfo, StationObs
from skycheck.ml.weather_features import FeatureBuilder, WeatherObservation
from skycheck.ml.weather_forecast import evaluate_forecast_segment
from skycheck.ml.weather_model import WeatherPrediction

NOW = datetime(2026, 6, 19, 18, 0, tzinfo=UTC)
SEGMENT = SegmentInfo(segment_id="LAL-TPA", stations=["KLAL"])


class HorizonModel:
    def __init__(self) -> None:
        self.requested: list[datetime] = []

    def predict_segment(self, segment, *, issue_at, valid_at, features):  # type: ignore[no-untyped-def]
        self.requested.append(valid_at)
        probability = 0.8 if valid_at > issue_at else 0.1
        return WeatherPrediction(
            probability,
            "unknown",
            Fact(
                id="synthetic-model-fact",
                kind="prediction",
                text="Synthetic forecast.",
                values={"p_below_limits": probability},
                source="Synthetic integration test",
                observed_at=issue_at,
                sim=True,
            ),
            (("KLAL", probability),),
        )


def observation(**updates: object) -> StationObs:
    base = StationObs(
        icao="KLAL",
        missing=False,
        observed_at=NOW - timedelta(minutes=5),
        visibility_mi=10,
        ceiling_ft=4000,
        sky_reported=True,
    )
    return base.model_copy(update=updates)


def result(model=None, *, valid_at=NOW, obs=None, **kwargs):  # type: ignore[no-untyped-def]
    return evaluate_forecast_segment(
        model,
        SEGMENT,
        [observation() if obs is None else obs],
        features=FeatureBuilder(
            [
                WeatherObservation(
                    "KLAL",
                    NOW - timedelta(minutes=5),
                    visibility_mi=10,
                    ceiling_ft=4000,
                    sky_reported=True,
                )
            ]
        ),
        issue_at=NOW,
        valid_at=valid_at,
        traffic_color="green",
        hazards_checked=True,
        **kwargs,
    )


@pytest.mark.parametrize("minutes", [40, 40.5, 180])
def test_future_arrival_uses_future_forecast_without_aging_current_data_into_an_outage(
    minutes: float,
) -> None:
    model = HorizonModel()
    now = result(model)
    future_at = NOW + timedelta(minutes=minutes)
    future = result(model, valid_at=future_at)
    assert now.status.color == "green" and future.status.color == "red"
    assert future.status.valid_at == future_at and future.status.p_below_limits == 0.8
    assert not future.status.missing_stations
    assert model.requested == [NOW, future_at]


def test_unavailable_model_is_no_prediction_not_green() -> None:
    output = result()
    assert output.prediction is None and output.status.color == "yellow"
    assert "NO_PREDICTION" in {hit.rule_id for hit in output.status.hits}


@pytest.mark.parametrize(
    "updates",
    [
        {"missing": True},
        {"visibility_mi": None},
        {"sky_reported": False},
        {"observed_at": NOW - timedelta(minutes=91)},
    ],
)
def test_missing_current_data_stays_red_even_without_model(updates: dict[str, object]) -> None:
    output = result(obs=observation(**updates))
    assert output.status.color == "red" and output.status.missing_stations == ["KLAL"]


def test_clear_forecast_cannot_erase_observed_danger_or_failed_feed() -> None:
    model = HorizonModel()  # .1 at NOW, so model contributes no warning
    assert result(model, obs=observation(visibility_mi=2)).status.color == "red"
    feed = RuleHit(
        rule_id="NO_DATA", color="red", message="feed unavailable", threshold_source="SkyCheck spec"
    )
    assert result(model, freshness_hits=[feed]).status.color == "red"
