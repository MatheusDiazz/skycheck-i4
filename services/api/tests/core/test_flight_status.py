"""A flight's color is the worst color at ITS OWN segment ETAs; unknown is red; AI only raises."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from hypothesis import given
from hypothesis import strategies as st

from skycheck.contracts import (
    SEVERITY,
    Color,
    Flight,
    FlightSegmentTiming,
    RuleHit,
    SegmentStatus,
)
from skycheck.core.flight_status import flight_color, flight_state, rederive
from skycheck.core.timing import Leg
from skycheck.sim.schedule import Scheduled, build_flight

T0 = datetime(2026, 11, 26, 15, 0, tzinfo=UTC)


NO_PREDICTION = RuleHit(
    rule_id="NO_PREDICTION",
    color="yellow",
    message="no forecast model yet",
    threshold_source="SkyCheck spec",
)


def status(seg: str, color: Color, p: float | None = 0.1) -> SegmentStatus:
    return SegmentStatus(
        hits=[NO_PREDICTION] if p is None else [],
        segment_id=seg,
        valid_at=T0,
        color=color,
        weather_color=color,
        traffic_color="green",
        p_below_limits=p,
        stations=["KLAL"],
    )


def timing(seg: str, start_min: int, end_min: int) -> FlightSegmentTiming:
    return FlightSegmentTiming(
        segment_id=seg,
        enter_at=T0 + timedelta(minutes=start_min),
        exit_at=T0 + timedelta(minutes=end_min),
    )


TIMINGS = [timing("ISM-MCO", 0, 10), timing("ISM-STX", 10, 30), timing("LAL-STX", 30, 40)]


def test_only_the_segments_the_flight_crosses_count() -> None:
    sts = [
        status("ISM-MCO", "green"),
        status("ISM-STX", "green"),
        status("LAL-STX", "green"),
        status("MCO-MLB", "red"),
    ]
    assert flight_color(TIMINGS, sts) == "green"


def test_a_later_segment_worse_than_the_first_makes_the_flight_worse() -> None:
    sts = [status("ISM-MCO", "green"), status("ISM-STX", "green"), status("LAL-STX", "red")]
    assert flight_color(TIMINGS, sts) == "red"  # the flight's own last leg, 30 min out
    assert flight_color(TIMINGS[:2], sts) == "green"  # a flight that never reaches it


def test_yellow_in_the_middle_is_yellow() -> None:
    sts = [status("ISM-MCO", "green"), status("ISM-STX", "yellow"), status("LAL-STX", "green")]
    assert flight_color(TIMINGS, sts) == "yellow"


def test_missing_or_duplicate_segment_status_is_red() -> None:
    ok = [status("ISM-MCO", "green"), status("ISM-STX", "green")]
    assert flight_color(TIMINGS, ok) == "red"  # LAL-STX has none
    dup = [*ok, status("LAL-STX", "green"), status("LAL-STX", "green")]
    assert flight_color(TIMINGS, dup) == "red"
    assert flight_color([], ok) == "red"


def test_no_prediction_yellow_is_kept() -> None:
    sts = [
        status("ISM-MCO", "yellow", None),
        status("ISM-STX", "green"),
        status("LAL-STX", "green"),
    ]
    assert flight_color(TIMINGS, sts) == "yellow"


def test_m5_seam_probability_can_only_raise() -> None:
    sts = [status("ISM-MCO", "green"), status("ISM-STX", "green"), status("LAL-STX", "green")]
    late_bad = lambda seg, at: 0.7 if seg == "LAL-STX" else 0.05  # noqa: E731
    assert flight_color(TIMINGS, sts, late_bad) == "red"
    mild = lambda seg, at: 0.4 if at == TIMINGS[1].exit_at else 0.05  # noqa: E731
    assert flight_color(TIMINGS, sts, mild) == "yellow"
    # no prediction is never neutral: all-green statuses must not make a green flight
    assert flight_color(TIMINGS, sts, lambda seg, at: None) == "yellow"
    one_gap = lambda seg, at: None if at == TIMINGS[2].exit_at else 0.05  # noqa: E731
    assert flight_color(TIMINGS, sts, one_gap) == "yellow"
    assert flight_color(TIMINGS, sts, lambda seg, at: 0.05) == "green"
    # a rosy prediction never lowers an observed red
    red = [status("ISM-MCO", "red"), status("ISM-STX", "green"), status("LAL-STX", "green")]
    assert flight_color(TIMINGS, red, lambda seg, at: 0.0) == "red"
    # an invalid probability is red NO_DATA, never green
    assert flight_color(TIMINGS, sts, lambda seg, at: 7.0) == "red"


@given(
    colors=st.lists(st.sampled_from(["green", "yellow", "red"]), min_size=3, max_size=3),
    ps=st.lists(st.one_of(st.none(), st.floats(0, 1)), min_size=3, max_size=3),
)
def test_prediction_never_lowers_the_flight_color(
    colors: list[Color], ps: list[float | None]
) -> None:
    sts = [status(t.segment_id, c) for t, c in zip(TIMINGS, colors, strict=True)]
    base = flight_color(TIMINGS, sts)
    pmap = {t.segment_id: p for t, p in zip(TIMINGS, ps, strict=True)}
    with_p = flight_color(TIMINGS, sts, lambda seg, at: pmap[seg])
    assert SEVERITY[with_p] >= SEVERITY[base]


def test_only_an_approved_flight_follows_the_clock() -> None:
    before, mid, after = (
        T0 - timedelta(minutes=1),
        T0 + timedelta(minutes=5),
        T0 + timedelta(hours=1),
    )
    assert flight_state("approved", TIMINGS, before) == "approved"
    assert flight_state("approved", TIMINGS, T0) == "airborne"
    assert flight_state("approved", TIMINGS, mid) == "airborne"
    assert flight_state("airborne", TIMINGS, after) == "landed"
    assert flight_state("approved", TIMINGS, after) == "landed"
    # rule 6: nothing a human has not approved ever flies, whatever the clock says
    for t in (before, mid, after):
        assert flight_state("scheduled", TIMINGS, t) == "scheduled"
        assert flight_state("held", TIMINGS, t) == "held"
    assert flight_state("landed", TIMINGS, before) == "landed"


def test_raising_prediction_callback_is_red_through_build_flight_and_rederive() -> None:
    def boom(seg: str, at: datetime) -> float | None:
        raise RuntimeError("model crashed")

    sts = [status(t.segment_id, "green") for t in TIMINGS]
    assert rederive(_flight("green"), sts, T0, boom).status == "red"
    leg = Leg("ISM-MCO", (-81.0, 28.0), (-81.0, 28.1))
    item = Scheduled(101, "ORL-STX", T0, 150.0, 2000)
    f = build_flight(item, [leg], [status("ISM-MCO", "green")], T0, boom)
    assert f.status == "red" and f.timings == [] and f.sim is True


def _flight(color: Color = "green") -> Flight:
    return Flight(
        id="SIM-101",
        route_id="ORL-STX",
        departure_at=T0,
        cruise_mph=150,
        cruise_alt_ft=2000,
        timings=TIMINGS,
        status=color,
        state="scheduled",
    )


def test_rederive_turns_a_stored_green_red_when_statuses_go_red() -> None:
    red = [status(t.segment_id, "red") for t in TIMINGS]
    out = rederive(_flight("green"), red, T0 - timedelta(minutes=5))
    assert out.status == "red" and out.sim is True
    assert rederive(_flight("green"), [], T0).status == "red"  # no statuses at all


def test_rederive_failure_is_red_not_dropped() -> None:
    class Boom:
        def __iter__(self) -> None:
            raise RuntimeError("boom")

    out = rederive(_flight("green"), Boom(), T0)  # type: ignore[arg-type]
    assert out.status == "red" and out.id == "SIM-101"


def test_build_flight_unknown_route_is_red_with_no_timings() -> None:
    item = Scheduled(101, "NOPE-ROUTE", T0, 150.0, 2000)
    f = build_flight(item, None, [], T0)
    assert f.status == "red" and f.timings == [] and f.sim is True
    leg = Leg("ISM-MCO", (-81.0, 28.0), (-81.0, 28.1))
    ok = build_flight(item, [leg], [status("ISM-MCO", "yellow")], T0)
    assert ok.status == "yellow" and len(ok.timings) == 1
