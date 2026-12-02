"""Timing math against hand-calculated cases (no clock, no network)."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta

import pytest

from skycheck.config import REPO_ROOT
from skycheck.core.geo import EARTH_RADIUS_MI
from skycheck.core.timing import Leg, arrival_at, flight_timings, leg_duration, leg_length_mi
from skycheck.sim.schedule import load_routes

T0 = datetime(2026, 11, 26, 15, 0, tzinfo=UTC)
# Hand calculation: one degree of arc = pi * R / 180 with R = 6,371,008.8 m / 1,609.344
# m per mile = 3958.7613 mi, so 1 degree = 69.0934 mi.
DEG_MI = 69.0934


def test_one_degree_leg_at_150_mph() -> None:
    leg = Leg("A-B", (-82.0, 28.0), (-82.0, 29.0))  # due north, 1 degree
    assert leg_length_mi(leg) == pytest.approx(DEG_MI, abs=1e-3)
    assert math.isclose(DEG_MI, math.pi * EARTH_RADIUS_MI / 180, abs_tol=1e-3)
    # 69.0934 mi / 150 mph = 0.460623 h = 1658.2 s
    assert leg_duration(leg, 150).total_seconds() == pytest.approx(1658.2, abs=0.5)


def test_two_legs_chain_enter_to_exit() -> None:
    legs = [
        Leg("A-B", (-82.0, 28.0), (-82.0, 29.0)),  # 69.0934 mi
        Leg("B-C", (-82.0, 29.0), (-82.0, 29.5)),  # 34.5467 mi
    ]
    t = flight_timings(T0, legs, 150)
    # 69.0934/150 h = 1658.2 s; 34.5467/150 h = 829.1 s
    assert t[0].enter_at == T0
    assert (t[0].exit_at - T0).total_seconds() == pytest.approx(1658.2, abs=0.5)
    assert t[1].enter_at == t[0].exit_at
    assert (t[1].exit_at - t[1].enter_at).total_seconds() == pytest.approx(829.1, abs=0.5)
    assert arrival_at(t) == t[1].exit_at
    assert (arrival_at(t) - T0).total_seconds() == pytest.approx(2487.3, abs=1.0)


def test_faster_is_shorter_and_distance_is_speed_times_time() -> None:
    leg = Leg("A-B", (-82.0, 28.0), (-81.0, 28.0))
    slow, fast = leg_duration(leg, 120), leg_duration(leg, 200)
    assert slow > fast
    assert slow.total_seconds() * 120 / 3600 == pytest.approx(leg_length_mi(leg))
    assert fast.total_seconds() * 200 / 3600 == pytest.approx(leg_length_mi(leg))


def test_real_leg_lal_tpa_matches_a_hand_estimate() -> None:
    # LAL (-82.019, 27.98764) -> TPA (-82.53325, 27.97547): 0.51425 deg lon at ~27.98 deg
    # lat is 0.51425 * 69.0934 * cos(27.98 deg) = 31.37 mi, plus 0.012 deg lat = 0.84 mi of
    # drift that adds ~0.01 mi: about 31.4 mi, so ~15.7 min at 120 mph.
    legs = load_routes(REPO_ROOT / "data")["TPA-STX"]
    lal_tpa = legs[0]
    assert lal_tpa.segment_id == "LAL-TPA"
    assert leg_length_mi(lal_tpa) == pytest.approx(31.4, abs=0.2)
    assert leg_duration(lal_tpa, 120).total_seconds() / 60 == pytest.approx(15.7, abs=0.15)


def test_direction_flag_reverses_the_leg() -> None:
    routes = load_routes(REPO_ROOT / "data")
    forward = routes["ORL-TPA"][-1]  # LAL-TPA flown LAL -> TPA
    backward = routes["TPA-STX"][0]  # LAL-TPA flown TPA -> LAL
    assert forward.segment_id == backward.segment_id == "LAL-TPA"
    assert forward.start == backward.end and forward.end == backward.start


def test_every_route_is_a_connected_chain() -> None:
    for route_id, legs in load_routes(REPO_ROOT / "data").items():
        for a, b in zip(legs, legs[1:], strict=False):
            assert a.end == b.start, f"{route_id}: {a.segment_id} -> {b.segment_id}"


@pytest.mark.parametrize("mph", [119.9, 200.1, 0, -5, math.nan, math.inf])
def test_speed_outside_the_plan_envelope_is_rejected(mph: float) -> None:
    leg = Leg("A-B", (-82.0, 28.0), (-82.0, 29.0))
    with pytest.raises(ValueError, match="outside"):
        leg_duration(leg, mph)
    with pytest.raises(ValueError, match="outside"):
        flight_timings(T0, [leg], mph)


def test_naive_departure_and_empty_legs_are_rejected() -> None:
    leg = Leg("A-B", (-82.0, 28.0), (-82.0, 29.0))
    with pytest.raises(ValueError, match="timezone"):
        flight_timings(datetime(2026, 1, 1, 12), [leg], 150)
    with pytest.raises(ValueError, match="at least one leg"):
        flight_timings(T0, [], 150)
    with pytest.raises(ValueError):
        arrival_at([])


def test_zero_length_leg_takes_no_time() -> None:
    leg = Leg("A-B", (-82.0, 28.0), (-82.0, 28.0))
    t = flight_timings(T0, [leg], 150)
    assert t[0].enter_at == t[0].exit_at == T0 + timedelta(0)
