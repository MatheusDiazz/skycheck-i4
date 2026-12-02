"""Hand-computed cases for core/conflict.py (AGENTS.md rules 2 and 3).

Geometry: everything sits at latitude LAT0. 1 mph = 1/60 mi per minute. Offsets in miles
are turned into degrees with the same sphere as core/geo.py, so distances are exact for
north-south offsets and within about 1e-3 mi for 20-60 mi east-west offsets.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from skycheck.contracts import SEVERITY, Color, RuleHit, TrackPoint
from skycheck.core import thresholds as th
from skycheck.core.conflict import (
    CannotPredict,
    Conflict,
    Prediction,
    SimPath,
    TrafficPath,
    check_conflicts,
    check_pair,
    combine_predictions,
    predict_track,
    sim_position_at,
    worst_color,
)
from skycheck.core.geo import EARTH_RADIUS_MI

NOW = datetime(2026, 11, 24, 18, 0, tzinfo=UTC)
LAT0, LON0 = 28.0, -81.5
MI_LAT = EARTH_RADIUS_MI * math.pi / 180  # miles per degree of latitude
MI_LON = MI_LAT * math.cos(math.radians(LAT0))


def at(east_mi: float, north_mi: float) -> tuple[float, float]:
    return LAT0 + north_mi / MI_LAT, LON0 + east_mi / MI_LON


def track(
    east_mi: float,
    north_mi: float,
    east_mph: float,
    north_mph: float,
    alt: float | None = 2000,
    n: int = 3,
    t_last: datetime = NOW,
) -> list[TrackPoint]:
    """n observations 30 s apart, the last at `t_last` and at (east_mi, north_mi)."""
    out = []
    for i in range(n):
        back = (n - 1 - i) * 30 / 3600  # hours before the last point
        lat, lon = at(east_mi - east_mph * back, north_mi - north_mph * back)
        out.append(TrackPoint(lat=lat, lon=lon, alt_ft=alt, t=t_last - timedelta(hours=back)))
    return out


def sim(
    length_mi: float = 60,
    mph: float = 120,
    alt: float = 2000,
    north_mi: float = 0,
    dep: datetime = NOW,
    flight: str = "SIM-1",
) -> SimPath:
    return SimPath(flight, (at(0, north_mi), at(length_mi, north_mi)), dep, mph, alt)


def run(
    pts: list[TrackPoint],
    path: SimPath,
    entry_exit: tuple[tuple[float, float], ...] = (),
) -> Conflict | None:
    pred = predict_track("abc123", pts, NOW)
    assert isinstance(pred, Prediction)
    return check_pair(pred, path, NOW, entry_exit)


# ------------------------------------------------------------------ prediction


def test_velocity_and_positions() -> None:
    pred = predict_track("a", track(0, 0, 120, 60), NOW)
    assert isinstance(pred, Prediction)
    p = pred.path
    assert p.east_mph == pytest.approx(120, rel=1e-3)
    assert p.north_mph == pytest.approx(60, rel=1e-3)
    assert [x.t for x in pred.points] == [NOW + timedelta(minutes=k) for k in range(2, 11)]
    # 5 min at 120 mph east / 60 mph north = 10 mi east, 5 mi north
    lat, lon, alt = p.position_at(NOW + timedelta(minutes=5))
    assert (lat - LAT0) * MI_LAT == pytest.approx(5, abs=0.01)
    assert (lon - LON0) * MI_LON == pytest.approx(10, abs=0.01)
    assert alt == 2000


def test_vertical_rate_extrapolated_and_floored_at_zero() -> None:
    pts = track(0, 0, 100, 0)
    pts = [p.model_copy(update={"alt_ft": 2000 - 100 * (2 - i)}) for i, p in enumerate(pts)]
    # 100 ft per 30 s = 200 fpm climb
    pred = predict_track("a", pts, NOW)
    assert isinstance(pred, Prediction)
    assert pred.path.vrate_fpm == pytest.approx(200)
    assert pred.points[0].alt_ft == pytest.approx(2000 + 200 * 2)
    low = [p.model_copy(update={"alt_ft": 100 + 100 * (2 - i)}) for i, p in enumerate(pts)]
    pred2 = predict_track("a", low, NOW)
    assert isinstance(pred2, Prediction)
    assert pred2.points[-1].alt_ft == 0  # descending 200 fpm for 10 min never goes below 0


def test_uncertainty_radius_grows_linearly_with_time_since_last_observation() -> None:
    pred = predict_track("a", track(0, 0, 100, 0), NOW)
    assert isinstance(pred, Prediction)
    base, g = th.PRED_RADIUS_BASE.value, th.PRED_RADIUS_GROWTH.value
    assert [x.radius_mi for x in pred.points] == pytest.approx([base + g * k for k in range(2, 11)])
    # an observation that is 60 s old starts with a bigger radius
    old = predict_track("a", track(0, 0, 100, 0, t_last=NOW - timedelta(seconds=60)), NOW)
    assert isinstance(old, Prediction)
    assert old.points[0].radius_mi == pytest.approx(base + g * 3)
    assert old.points[0].radius_mi > pred.points[0].radius_mi


def _reason(pts: list[TrackPoint], **kw: float) -> str:
    r = predict_track("a", pts, NOW, **kw)
    assert isinstance(r, CannotPredict)
    return r.reason


def test_cannot_predict_cases() -> None:
    good = track(0, 0, 100, 0)
    assert "only 1" in _reason(good[:1])
    assert "only 0" in _reason([])
    assert "old" in _reason(track(0, 0, 100, 0, t_last=NOW - timedelta(seconds=361)))
    assert "old" in _reason(good, max_age_s=-1)
    assert "future" in _reason(track(0, 0, 100, 0, t_last=NOW + timedelta(seconds=60)))
    nan = [*good[:-1], good[-1].model_copy(update={"lat": float("nan")})]
    assert "non-finite" in _reason(nan)
    inf_alt = [*good[:-1], good[-1].model_copy(update={"alt_ft": float("inf")})]
    assert "non-finite" in _reason(inf_alt)
    assert "non-finite" in _reason([*good[:-1], good[-1].model_copy(update={"lat": 95.0})])
    assert "speed" in _reason(track(0, 0, 600, 0))
    assert "order" in _reason(list(reversed(good)))
    assert "apart" in _reason(
        [good[0], good[0].model_copy(update={"t": good[0].t + timedelta(seconds=1)})]
    )
    naive = [*good[:-1], good[-1].model_copy(update={"t": NOW.replace(tzinfo=None)})]
    assert "timezone" in _reason(naive)
    steep = [p.model_copy(update={"alt_ft": 1000 + 4000 * i}) for i, p in enumerate(good)]
    assert "vertical" in _reason(steep)
    r = predict_track("a", good, NOW.replace(tzinfo=None))
    assert isinstance(r, CannotPredict)


def test_unknown_altitude_prediction_has_none_altitude() -> None:
    pred = predict_track("a", track(0, 0, 100, 0, alt=None), NOW)
    assert isinstance(pred, Prediction)
    assert all(p.alt_ft is None for p in pred.points)


def test_vertical_rate_unknown_when_one_altitude_missing() -> None:
    pts = track(0, 0, 100, 0)
    pts[0] = pts[0].model_copy(update={"alt_ft": None})
    pred = predict_track("a", pts, NOW)
    assert isinstance(pred, Prediction)
    assert pred.path.vrate_fpm == 0


# ------------------------------------------------------------------ SIM path


def test_sim_position_before_during_after() -> None:
    path = SimPath("S", (at(0, 0), at(30, 0), at(30, 30)), NOW, 120, 1500)
    assert sim_position_at(path, NOW - timedelta(seconds=1)) is None
    mid = sim_position_at(path, NOW + timedelta(minutes=7.5))  # 15 mi along leg 1
    assert mid is not None
    assert (mid.lon - LON0) * MI_LON == pytest.approx(15, abs=0.01)
    assert mid.alt_ft == 1500
    # 30 mi at 120 mph = 15 min; then 30 mi north takes 15 more
    turn = sim_position_at(path, NOW + timedelta(minutes=20))  # 10 mi up leg 2
    assert turn is not None
    assert (turn.lat - LAT0) * MI_LAT == pytest.approx(10, abs=0.01)
    assert sim_position_at(path, NOW + timedelta(minutes=30, seconds=1)) is None
    end = sim_position_at(path, NOW + timedelta(minutes=29.99))
    assert end is not None
    assert (end.lat - LAT0) * MI_LAT == pytest.approx(30, abs=0.1)


def test_sim_path_validation() -> None:
    with pytest.raises(ValueError):
        SimPath("S", (at(0, 0),), NOW, 120, 1500)
    with pytest.raises(ValueError):
        SimPath("S", (at(0, 0), at(1, 0)), NOW.replace(tzinfo=None), 120, 1500)
    with pytest.raises(ValueError):
        SimPath("S", (at(0, 0), at(1, 0)), NOW, 0, 1500)
    with pytest.raises(ValueError):
        SimPath("S", (at(0, 0), at(1, 0)), NOW, float("nan"), 1500)
    with pytest.raises(ValueError):
        SimPath("S", (at(0, 0), (95.0, 0.0)), NOW, 120, 1500)
    with pytest.raises(ValueError):
        sim_position_at(sim(), NOW.replace(tzinfo=None))


def test_sim_zero_length_leg() -> None:
    path = SimPath("S", (at(0, 0), at(0, 0), at(10, 0)), NOW, 120, 1500)
    assert sim_position_at(path, NOW) is not None


# ------------------------------------------------------------------ CPA cases


def test_head_on_is_red_with_hand_computed_warning() -> None:
    # closing at 4 mi/min from 20 mi apart: meet at 5 min. Red once
    # 4*(5-t) <= 1 + 0.1 + 0.25 t  ->  t = 18.9 / 4.25 = 4.447 min.
    c = run(track(20, 0, -120, 0), sim())
    assert c is not None
    assert c.color == "red" and c.hit.rule_id == "TRAFFIC_IN_ZONE"
    assert c.min_horizontal_mi < 0.03
    assert (c.t_cpa - NOW).total_seconds() == pytest.approx(300, abs=1)
    assert c.minutes_of_warning == pytest.approx(4.447, abs=0.03)
    assert c.vertical_ft == 0
    assert c.hit.threshold == 1.0
    assert c.hit.threshold_source == "TEAM DEMO SETTING"
    assert c.method == "straight_line"


def test_crossing_hand_computed() -> None:
    # SIM east at 2 mi/min. Traffic starts (10,-12) going north 2 mi/min.
    # d^2 = (2t-10)^2 + (2t-12)^2, minimum at t=5.5: dx=1, dy=-1, d=sqrt(2)
    c = run(track(10, -12, 0, 120), sim())
    assert c is not None
    assert c.color == "red"
    assert c.min_horizontal_mi == pytest.approx(math.sqrt(2), abs=0.01)
    assert (c.t_cpa - NOW).total_seconds() == pytest.approx(330, abs=1)


def test_crossing_that_misses_is_green() -> None:
    # arrives at the crossing at t=10: min at t=7.5, dx=5, dy=-5, d=7.07 mi > 2 + 1.975
    assert run(track(10, -20, 0, 120), sim()) is None


def test_parallel_offset_is_yellow_when_uncertainty_reaches_near_zone() -> None:
    # constant 4.0 mi apart. Near: 4 <= 2 + (0.1 + 0.25 t) -> t = 7.6. Red never (r<=2.6).
    c = run(track(0, 4, 120, 0), sim())
    assert c is not None
    assert c.color == "yellow" and c.hit.rule_id == "TRAFFIC_NEAR"
    assert c.min_horizontal_mi == pytest.approx(4.0, abs=1e-6)
    assert c.minutes_of_warning == pytest.approx(7.6, abs=0.02)
    assert c.hit.threshold == 2.0


def test_parallel_far_is_green() -> None:
    assert run(track(0, 10, 120, 0), sim()) is None


def test_diverging_is_green() -> None:
    # same start, opposite directions: 8 mi apart at t=2 already, 2 + 0.6 near limit
    assert run(track(-10, 0, -120, 0), sim()) is None


def test_same_point_stationary_traffic() -> None:
    # hovering traffic 10 mi along the SIM path: SIM reaches it at 5 min
    c = run(track(10, 0, 0, 0), sim())
    assert c is not None and c.color == "red"
    assert c.min_horizontal_mi < 0.02
    assert (c.t_cpa - NOW).total_seconds() == pytest.approx(300, abs=1)


def test_sim_not_airborne_in_window_has_no_conflict() -> None:
    late = sim(dep=NOW + timedelta(minutes=30))
    assert run(track(10, 0, 0, 0), late) is None
    landed = sim(length_mi=2)  # lands after 1 min, before the 2..10 min window
    assert run(track(6, 0, 0, 0), landed) is None


# ------------------------------------------------------------------ vertical


def _stationary(alt: float | None, t_ref: datetime) -> Prediction:
    lat, lon = at(20, 0)
    return Prediction(TrafficPath("abc123", t_ref, lat, lon, alt, 0.0, 0.0, 0.0), ())


def test_vertical_exactly_500_ft_is_in_zone() -> None:
    # t_ref at the window end: allowance is 0 at the only sample (SIM 20 mi along),
    # so the boundary is exactly 500 ft
    t_ref = NOW + timedelta(minutes=10)
    on = check_pair(_stationary(2500, t_ref), sim(alt=2000), NOW)
    assert on is not None and on.color == "red" and on.vertical_ft == 500
    over = check_pair(_stationary(2500.5, t_ref), sim(alt=2000), NOW)
    assert over is not None and over.color == "yellow"  # within 2x vertical zone
    way = check_pair(_stationary(3000.5, t_ref), sim(alt=2000), NOW)
    assert way is None  # 1000.5 ft > 2 x 500
    exact_near = check_pair(_stationary(3000, t_ref), sim(alt=2000), NOW)
    assert exact_near is not None and exact_near.color == "yellow"


def test_vertical_allowance_grows_with_prediction_age() -> None:
    # observed now, hovering: at 5 min the allowance is 250 ft, so 700 ft apart is red
    c = run(track(10, 0, 0, 0, alt=2700), sim(alt=2000))
    assert c is not None and c.color == "red"


def test_unknown_altitude_counts_as_in_zone() -> None:
    c = run(track(10, 0, 0, 0, alt=None), sim(alt=2000))
    assert c is not None and c.color == "red"
    assert c.vertical_ft is None
    assert "altitude unknown" in c.hit.message


def test_large_vertical_separation_is_green() -> None:
    assert run(track(10, 0, 0, 0, alt=9000), sim(alt=2000)) is None


# ------------------------------------------------------------------ entry/exit


def test_entry_exit_point_widens_lateral_zone() -> None:
    # 4 mi parallel offset: normal zone 1 mi -> only yellow. Near the SIM path's position at
    # t=10 min (20 mi east) the zone is 1.5 mi: red once 4 <= 1.5 + 0.1 + 0.25 t -> t=9.6.
    pts = track(0, 4, 120, 0)
    plain = run(pts, sim())
    assert plain is not None and plain.color == "yellow"
    lon, lat = at(20, 0)[1], at(20, 0)[0]
    near = run(pts, sim(), ((lon, lat),))
    assert near is not None and near.color == "red"
    assert near.minutes_of_warning == pytest.approx(9.6, abs=0.02)
    assert near.hit.threshold == 1.5
    far_lon, far_lat = at(20, 30)[1], at(20, 30)[0]
    far = run(pts, sim(), ((far_lon, far_lat),))
    assert far is not None and far.color == "yellow"


# ------------------------------------------------------------------ report + combine


def test_check_conflicts_reports_unpredictable_not_green() -> None:
    report = check_conflicts(
        [
            ("good", track(20, 0, -120, 0)),
            ("stale", track(20, 0, -120, 0, t_last=NOW - timedelta(hours=1))),
            ("one", track(0, 0, 0, 0, n=1)),
        ],
        [sim()],
        NOW,
    )
    assert [c.icao24 for c in report.conflicts] == ["good"]
    assert sorted(u.icao24 for u in report.unpredictable) == ["one", "stale"]
    assert report.worst == "red"


def test_only_unpredictable_tracks_is_not_a_clean_result() -> None:
    report = check_conflicts([("one", track(0, 0, 0, 0, n=1))], [sim()], NOW)
    assert report.conflicts == ()
    assert len(report.unpredictable) == 1


def test_report_sorted_red_first() -> None:
    report = check_conflicts(
        [("yel", track(0, 4, 120, 0)), ("red", track(20, 0, -120, 0))], [sim()], NOW
    )
    assert [c.color for c in report.conflicts] == ["red", "yellow"]


def _conflict(color: Color, icao: str = "a", flight: str = "S", warn: float = 5.0) -> Conflict:
    t = NOW + timedelta(minutes=warn)
    return Conflict(
        icao24=icao,
        sim_flight_id=flight,
        color=color,
        t_first=t,
        t_cpa=t,
        min_horizontal_mi=1.0,
        vertical_ft=0.0,
        uncertainty_mi=0.5,
        minutes_of_warning=warn,
        hit=RuleHit(
            rule_id="TRAFFIC_IN_ZONE" if color == "red" else "TRAFFIC_NEAR",
            color=color,
            message="m",
            threshold_source="TEAM DEMO SETTING",
        ),
    )


def test_combine_keeps_the_more_cautious() -> None:
    out = combine_predictions([_conflict("yellow")], [_conflict("red")])
    assert [(c.color, c.method) for c in out] == [("red", "learned")]
    out = combine_predictions([_conflict("red")], [_conflict("yellow")])
    assert [(c.color, c.method) for c in out] == [("red", "straight_line")]


def test_combine_keeps_pairs_seen_by_one_predictor() -> None:
    out = combine_predictions([_conflict("yellow", "a")], [_conflict("red", "b")])
    assert {(c.icao24, c.color) for c in out} == {("a", "yellow"), ("b", "red")}
    assert combine_predictions([], []) == ()


def test_combine_tie_prefers_earlier_warning() -> None:
    out = combine_predictions([_conflict("red", warn=5)], [_conflict("red", warn=3)])
    assert out[0].method == "learned" and out[0].minutes_of_warning == 3
    out = combine_predictions([_conflict("red", warn=3)], [_conflict("red", warn=5)])
    assert out[0].method == "straight_line"


def test_worst_color_empty_is_green() -> None:
    assert worst_color([]) == "green"


# ------------------------------------------------------------------ properties (rule 3)

colors = st.sampled_from(["green", "yellow", "red"])
conflicts_st = st.lists(
    st.builds(
        lambda col, i, f, w: _conflict(col, f"a{i}", f"S{f}", w),
        st.sampled_from(["yellow", "red"]),
        st.integers(0, 3),
        st.integers(0, 2),
        st.floats(2, 10),
    ),
    max_size=8,
)


@given(conflicts_st, conflicts_st)
def test_combining_never_lowers_worst_severity(a: list[Conflict], b: list[Conflict]) -> None:
    out = combine_predictions(a, b)
    for src in (a, b):
        assert SEVERITY[worst_color(out)] >= SEVERITY[worst_color(src)]
        for c in src:  # per pair too
            same = [o for o in out if o.key == c.key]
            assert same and SEVERITY[same[0].color] >= SEVERITY[c.color]


track_params = st.tuples(
    st.floats(-30, 30),  # east mi
    st.floats(-30, 30),  # north mi
    st.floats(-200, 200),  # east mph
    st.floats(-200, 200),  # north mph
    st.one_of(st.none(), st.floats(0, 5000)),
    st.integers(0, 4),
)


@given(st.lists(track_params, max_size=4), track_params)
def test_adding_a_track_never_lowers_worst_severity(
    base: list[tuple[float, float, float, float, float | None, int]],
    extra: tuple[float, float, float, float, float | None, int],
) -> None:
    def build(i: int, p: tuple[float, float, float, float, float | None, int]):  # type: ignore[no-untyped-def]
        return (f"t{i}", track(p[0], p[1], p[2], p[3], p[4], n=p[5]))

    sims = [sim(), sim(north_mi=3, flight="SIM-2")]
    before = check_conflicts([build(i, p) for i, p in enumerate(base)], sims, NOW)
    after = check_conflicts([build(i, p) for i, p in enumerate([*base, extra])], sims, NOW)
    assert SEVERITY[after.worst] >= SEVERITY[before.worst]
    assert {c.key for c in before.conflicts} <= {c.key for c in after.conflicts}


@given(st.lists(track_params, max_size=4))
def test_adding_a_sim_never_lowers_worst_severity(
    base: list[tuple[float, float, float, float, float | None, int]],
) -> None:
    tracks = [(f"t{i}", track(p[0], p[1], p[2], p[3], p[4], n=p[5])) for i, p in enumerate(base)]
    one = check_conflicts(tracks, [sim()], NOW)
    two = check_conflicts(tracks, [sim(), sim(north_mi=2, flight="SIM-2")], NOW)
    assert SEVERITY[two.worst] >= SEVERITY[one.worst]
    assert len(two.unpredictable) == len(one.unpredictable)


# ------------------------------------------------------------------ review fixes


def test_crossing_at_one_minute_is_red() -> None:
    # SIM at 2 mi/min is 2 mi east at +1 min; traffic reaches that point at +1 min too
    c = run(track(2, -2, 0, 120), sim())
    assert c is not None and c.color == "red"
    assert c.t_first < NOW + timedelta(minutes=2)
    assert c.minutes_of_warning < 2


def test_traffic_in_zone_now_and_moving_away_is_red() -> None:
    # 0.5 mi ahead of the departing SIM now, flying away north at 120 mph: gone by +2 min
    c = run(track(0.5, 0, 0, 120), sim())
    assert c is not None and c.color == "red"
    assert c.minutes_of_warning == 0


def test_climb_out_altitude_unknown_near_first_waypoint() -> None:
    # SIM departs at +3 min with cruise 3000 ft; traffic hovers 1 mi from the vertiport at 1200 ft
    s = sim(alt=3000, dep=NOW + timedelta(minutes=3))
    c = run(track(1, 0, 0, 0, alt=1200), s)
    assert c is not None and c.color == "red"
    # but traffic above cruise + allowance is not in zone
    assert run(track(1, 0, 0, 0, alt=9000), s) is None


def test_descent_altitude_unknown_near_last_waypoint() -> None:
    # SIM lands at the end of a 10 mi leg; traffic hovers at the vertiport at 800 ft
    s = SimPath("S", (at(0, 0), at(10, 0)), NOW, 120, 3000)
    c = run(track(10, 0, 0, 0, alt=800), s)
    assert c is not None and c.color == "red"


def test_mid_route_still_uses_cruise_altitude() -> None:
    s = sim(alt=3000)  # 60 mi route; traffic hovers 30 mi along at 1200 ft
    assert run(track(10, 0, 0, 0, alt=1200), s) is None


def test_non_finite_distance_counts_as_red() -> None:
    pred = Prediction(TrafficPath("x", NOW, float("nan"), LON0, 2000, 0.0, 0.0, 0.0), ())
    c = check_pair(pred, sim(), NOW)
    assert c is not None and c.color == "red"
    assert c.hit.observed is None
    nan_alt = Prediction(TrafficPath("x", NOW, LAT0, LON0, float("nan"), 0.0, 0.0, 0.0), ())
    c2 = check_pair(nan_alt, sim(), NOW)
    assert c2 is not None and c2.color == "red"
    wild = Prediction(TrafficPath("x", NOW, LAT0, LON0, 2000, 1e9, 0.0, 0.0), ())
    c3 = check_pair(wild, sim(), NOW)
    assert c3 is not None and c3.color == "red"
