"""core/timing: hand-calculated cases (distance / speed), no clock, no network."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from skycheck.config import REPO_ROOT
from skycheck.core import geo
from skycheck.core.timing import polyline_length_mi, segment_timings, travel_seconds

T0 = datetime(2026, 6, 18, 17, 40, tzinfo=UTC)


def test_30_miles_at_150_mph_is_12_minutes() -> None:
    assert travel_seconds(30, 150) == 12 * 60


def test_hand_cases() -> None:
    assert travel_seconds(60, 120) == 30 * 60  # 0.5 h
    assert travel_seconds(50, 200) == 15 * 60  # 0.25 h
    assert travel_seconds(100, 160) == 2250  # 37.5 min
    assert travel_seconds(0, 150) == 0
    assert travel_seconds(10, 180) == 200  # 1/18 h


def test_chain_of_segments_enter_is_previous_exit() -> None:
    t = segment_timings([("A-B", 30), ("B-C", 45), ("C-D", 15)], T0, 150)
    assert [x.segment_id for x in t] == ["A-B", "B-C", "C-D"]
    assert t[0].enter_at == T0
    assert t[0].exit_at == T0 + timedelta(minutes=12)
    assert t[1].enter_at == t[0].exit_at
    assert t[1].exit_at == t[1].enter_at + timedelta(minutes=18)  # 45 mi / 150 mph
    assert t[2].exit_at == T0 + timedelta(minutes=36)  # 90 mi total


def test_polyline_length_matches_haversine_legs() -> None:
    # one degree of latitude is ~69.09 mi on the sphere used by geo.py
    one_deg = polyline_length_mi([(-82.0, 27.0), (-82.0, 28.0)])
    assert one_deg == pytest.approx(geo.haversine_mi(27.0, -82.0, 28.0, -82.0))
    assert 68.5 < one_deg < 69.5
    two_legs = polyline_length_mi([(-82.0, 27.0), (-82.0, 28.0), (-82.0, 29.0)])
    assert two_legs == pytest.approx(2 * one_deg, rel=1e-3)


def test_polyline_needs_two_points() -> None:
    with pytest.raises(ValueError):
        polyline_length_mi([(-82.0, 27.0)])


@pytest.mark.parametrize("mph", [0, 119.9, 200.1, float("nan"), float("inf"), -150])
def test_speed_outside_the_fdot_envelope_is_rejected(mph: float) -> None:
    with pytest.raises(ValueError):
        travel_seconds(30, mph)


@pytest.mark.parametrize("miles", [-1, float("nan"), float("inf")])
def test_bad_distance_is_rejected(miles: float) -> None:
    with pytest.raises(ValueError):
        travel_seconds(miles, 150)


def test_naive_departure_is_rejected() -> None:
    with pytest.raises(ValueError):
        segment_timings([("A-B", 30)], datetime(2026, 6, 18, 17, 40), 150)  # noqa: DTZ001


def test_real_segment_lengths_are_plausible() -> None:
    """LAL-TPA is ~ 30 mi (Lakeland - Tampa); the committed polylines drive every ETA."""
    doc = json.loads((REPO_ROOT / "data/corridor/segments.geojson").read_text())
    lengths = {
        f["properties"]["id"]: polyline_length_mi([tuple(c) for c in f["geometry"]["coordinates"]])
        for f in doc["features"]
    }
    assert 25 < lengths["LAL-TPA"] < 45
    assert all(5 < v < 80 for v in lengths.values())
