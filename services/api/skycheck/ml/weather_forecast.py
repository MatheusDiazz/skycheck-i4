"""Adapter from model evidence at an ETA to the existing deterministic rules.

The worker/API remains responsible for re-aged inputs and complete hazard/feed
checks. This adapter never changes a flight action or lets a model lower severity.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from skycheck.contracts import Color, RuleHit, SegmentInfo, SegmentStatus, StationObs
from skycheck.core.rules import evaluate_segment
from skycheck.ml.weather_features import FeatureBuilder
from skycheck.ml.weather_model import WeatherModel, WeatherPrediction


@dataclass(frozen=True)
class ForecastSegmentResult:
    status: SegmentStatus
    prediction: WeatherPrediction | None


def evaluate_forecast_segment(
    model: WeatherModel | None,
    segment: SegmentInfo,
    observations: Sequence[StationObs],
    *,
    features: FeatureBuilder,
    issue_at: datetime,
    valid_at: datetime,
    traffic_color: Color,
    hazards_checked: bool,
    thunderstorm_distance_mi: float | None = None,
    freshness_hits: Sequence[RuleHit] = (),
) -> ForecastSegmentResult:
    """Use the requested future horizon; data freshness is measured at issue time."""
    prediction = (
        model.predict_segment(segment, issue_at=issue_at, valid_at=valid_at, features=features)
        if model is not None
        else None
    )
    status = evaluate_segment(
        segment,
        observations,
        valid_at=valid_at,
        data_at=issue_at,
        traffic_color=traffic_color,
        hazards_checked=hazards_checked,
        thunderstorm_distance_mi=thunderstorm_distance_mi,
        freshness_hits=freshness_hits,
        p_below_limits=prediction.p_below_limits if prediction is not None else None,
    )
    return ForecastSegmentResult(status, prediction)
