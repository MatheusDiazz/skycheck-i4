"""SIM schedule: seeded, deterministic, bounded, labeled (safety rule 8, AGENTS.md section 6)."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta

import pytest

from skycheck.config import REPO_ROOT
from skycheck.core import thresholds as th
from skycheck.sim.schedule import (
    DEMO_DAY,
    ROUTE_DEMAND_K,
    build_schedule,
    load_corridor,
    route_counts,
    sim_day,
)

CORRIDOR = load_corridor(REPO_ROOT / "data")


def test_same_day_same_flights() -> None:
    assert build_schedule("2026-06-18", CORRIDOR) == build_schedule("2026-06-18", CORRIDOR)


def test_other_day_other_flights() -> None:
    a = build_schedule("2026-11-26", CORRIDOR)
    b = build_schedule("2026-11-27", CORRIDOR)
    assert [(f.route_id, f.cruise_mph, f.departure_at.time()) for f in a] != [
        (f.route_id, f.cruise_mph, f.departure_at.time()) for f in b
    ]


@pytest.mark.parametrize("day", ["2026-06-18", "2026-11-26", "2027-01-05"])
def test_bounds_ids_and_order(day: str) -> None:
    flights = build_schedule(day, CORRIDOR)
    assert len(flights) == th.SIM_FLIGHTS_PER_DAY.value
    assert 20 <= len(flights) <= 40
    assert [f.id for f in flights] == [f"SIM-{101 + i}" for i in range(len(flights))]
    deps = [f.departure_at for f in flights]
    assert deps == sorted(deps)
    start = datetime.fromisoformat(day).replace(tzinfo=UTC) + timedelta(hours=12)
    end = start + timedelta(hours=14)
    for f in flights:
        assert th.CRUISE_MPH_MIN.value <= f.cruise_mph <= th.CRUISE_MPH_MAX.value
        assert th.CRUISE_ALT_MIN.value <= f.cruise_alt_ft <= th.CRUISE_ALT_MAX.value
        assert f.departure_at.tzinfo is not None
        assert start <= f.departure_at < end
        assert f.timings and f.timings[0].enter_at == f.departure_at
        for a, b in zip(f.timings, f.timings[1:], strict=False):
            assert b.enter_at == a.exit_at


def test_every_route_flies_both_directions_in_proportion_to_demand() -> None:
    flights = build_schedule("2026-11-26", CORRIDOR)
    by_route = Counter(f.route_id for f in flights)
    assert by_route == route_counts(len(flights), ROUTE_DEMAND_K)
    assert set(by_route) == {"ORL-TPA", "ORL-SPC", "ORL-STX", "TPA-STX"}
    for route in by_route:
        assert {f.reverse for f in flights if f.route_id == route} == {False, True}
    assert by_route["ORL-SPC"] < min(by_route["ORL-TPA"], by_route["ORL-STX"])  # smallest demand


def test_reverse_flights_fly_the_segments_backwards() -> None:
    flights = build_schedule("2026-11-26", CORRIDOR)
    fwd = next(f for f in flights if f.route_id == "ORL-TPA" and not f.reverse)
    rev = next(f for f in flights if f.route_id == "ORL-TPA" and f.reverse)
    assert [t.segment_id for t in fwd.timings] == ["ISM-MCO", "ISM-STX", "LAL-STX", "LAL-TPA"]
    assert [t.segment_id for t in rev.timings] == ["LAL-TPA", "LAL-STX", "ISM-STX", "ISM-MCO"]


def test_demo_day_has_the_tampa_to_orlando_flights_the_script_needs() -> None:
    flights = build_schedule(DEMO_DAY, CORRIDOR)
    pin_a = datetime(2026, 6, 18, 17, 40, tzinfo=UTC)
    pin_b = datetime(2026, 6, 18, 18, 10, tzinfo=UTC)
    pins = [
        f
        for f in flights
        if f.route_id == "ORL-TPA"
        and f.reverse
        and f.departure_at
        in {datetime(2026, 6, 18, 17, 40, tzinfo=UTC), datetime(2026, 6, 18, 18, 10, tzinfo=UTC)}
    ]
    assert len(pins) == 2  # 1:40 p.m. and 2:10 p.m. EDT
    assert pins[0].timings[0].segment_id == "LAL-TPA"  # leaves Tampa first
    assert len(flights) == th.SIM_FLIGHTS_PER_DAY.value


def test_route_counts_sum_to_total() -> None:
    for total in (1, 7, 32, 99):
        assert sum(route_counts(total, ROUTE_DEMAND_K).values()) == total


def test_too_many_flights_for_sim_ids_is_rejected() -> None:
    with pytest.raises(ValueError):
        build_schedule("2026-11-26", CORRIDOR, total=100)


def test_sim_day_rolls_over_at_0200z() -> None:
    assert sim_day(datetime(2026, 6, 19, 1, 30, tzinfo=UTC)).isoformat() == "2026-06-18"
    assert sim_day(datetime(2026, 6, 19, 2, 0, tzinfo=UTC)).isoformat() == "2026-06-19"
    assert sim_day(datetime(2026, 6, 18, 18, 0, tzinfo=UTC)).isoformat() == "2026-06-18"
