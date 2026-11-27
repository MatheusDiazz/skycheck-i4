"""core/conflict.py: dead reckoning, SIM positions, CPA, union of predictors, rule hits."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from skycheck.contracts import (
    SEVERITY,
    Fact,
    Flight,
    PredictedPoint,
    TrackPoint,
    TrafficTrack,
    worst,
)
from skycheck.core import conflict as cf
from skycheck.core import fact_ids, geo
from skycheck.core import thresholds as th
from skycheck.core.rules import evaluate_segment
from skycheck.core.thresholds import Threshold
from skycheck.core.timing import polyline_length_mi, segment_timings
from skycheck.ml.trajectory_model import NotEnoughHistory

from .conftest import inputs

T0 = datetime(2026, 6, 18, 18, 0, tzinfo=UTC)
LAT0, LON0 = 28.0, -82.0
LINES: dict[str, list[tuple[float, float]]] = {"AAA-BBB": [(LON0, LAT0), (-81.0, LAT0)]}
# AAA -> BBB (~5.9 mi) -> CCC (~5.9 mi) -> DDD, eastbound along 28 N
LINES3: dict[str, list[tuple[float, float]]] = {
    "AAA-BBB": [(LON0, LAT0), (-81.9, LAT0)],
    "BBB-CCC": [(-81.9, LAT0), (-81.8, LAT0)],
    "CCC-DDD": [(-81.8, LAT0), (-81.0, LAT0)],
}
SEGS3 = ("AAA-BBB", "BBB-CCC", "CCC-DDD")
MPD = geo.EARTH_RADIUS_MI * math.pi / 180.0
REPO = Path(__file__).resolve().parents[4]


def off(x_mi: float, y_mi: float) -> tuple[float, float]:
    """(lat, lon) x mi east, y mi north of AAA."""
    return LAT0 + y_mi / MPD, LON0 + x_mi / (MPD * math.cos(math.radians(LAT0)))


def flight(
    *,
    fid: str = "SIM-116",
    dep: datetime = T0,
    mph: float = 120,
    alt: int = 1500,
    origin: str = "AAA",
    dest: str = "BBB",
    segs: Sequence[str] = ("AAA-BBB",),
    lines: dict[str, list[tuple[float, float]]] | None = None,
    state: str = "airborne",
) -> Flight:
    lines = lines or LINES
    timings = segment_timings([(s, polyline_length_mi(lines[s])) for s in segs], dep, mph)
    return Flight(
        id=fid,
        route_id=f"{origin}-{dest}",
        origin=origin,
        destination=dest,
        departure_at=dep,
        cruise_mph=mph,
        cruise_alt_ft=alt,
        timings=timings,
        status="green",
        state=state,  # type: ignore[arg-type]
    )


def track(
    x: float,
    y: float,
    ve: float = 0.0,
    vn: float = 0.0,
    *,
    alt: float | None = 1500,
    climb: float = 0.0,
    icao: str = "abc123",
    callsign: str | None = "N123AB",
    at: datetime = T0,
    sim: bool = False,
) -> TrafficTrack:
    """Fixes at at-60 s and at; position (x, y) mi at `at`, velocity mi/min, climb ft/min."""
    pts = []
    for dt_min in (-1.0, 0.0):
        lat, lon = off(x + ve * dt_min, y + vn * dt_min)
        a = None if alt is None else alt + climb * dt_min
        pts.append(TrackPoint(lat=lat, lon=lon, alt_ft=a, t=at + timedelta(minutes=dt_min)))
    return TrafficTrack(
        icao24=icao, callsign=callsign, sim=sim, positions=pts, source="OpenSky", observed_at=at
    )


def along_sim(dy: float = 0.0, radius: float = 0.5, alt: float | None = 1500):  # type: ignore[no-untyped-def]
    """A learned predictor that puts the aircraft on the SIM taxi's path (offset dy north)."""

    def fn(pts: Sequence[TrackPoint]) -> list[PredictedPoint]:
        out = []
        for h in (2, 4, 6, 8, 10):
            lat, lon = off(2.0 * h, dy)
            out.append(
                PredictedPoint(
                    lat=lat, lon=lon, alt_ft=alt, t=T0 + timedelta(minutes=h), radius_mi=radius
                )
            )
        return out

    return fn


def zero_dr_radius(monkeypatch: pytest.MonkeyPatch, base: float = 0.0) -> None:
    monkeypatch.setattr(th, "DR_RADIUS_BASE", Threshold(base, "mi", th.TEAM))
    monkeypatch.setattr(th, "DR_RADIUS_PER_MIN", Threshold(0.0, "mi/min", th.TEAM))


def run(tracks: Sequence[TrafficTrack], flights: Sequence[Flight] | None = None, **kw):  # type: ignore[no-untyped-def]
    return cf.check_conflicts(
        tracks,
        flights if flights is not None else [flight()],
        kw.pop("lines", LINES),
        kw.pop("entry_exit", {}),
        kw.pop("now", T0),
        **kw,
    )


# ------------------------------------------------------------------ dead reckoning
def test_dead_reckon_constant_velocity_math() -> None:
    tr = track(0, 0, ve=2.0, climb=100)  # 120 mph east, climbing 100 ft/min
    preds = cf.dead_reckon(tr.positions)
    assert [p.t for p in preds] == [T0 + timedelta(minutes=h) for h in (2, 4, 6, 8, 10)]
    for h, p in zip((2, 4, 6, 8, 10), preds, strict=True):
        lat, lon = off(2.0 * h, 0)
        assert geo.haversine_mi(p.lat, p.lon, lat, lon) < 0.05  # great circle vs parallel
        assert p.alt_ft == pytest.approx(1500 + 100 * h)
        assert p.radius_mi == pytest.approx(0.25 + 0.15 * h)
    assert preds[0].radius_mi == pytest.approx(0.55)
    assert preds[-1].radius_mi == pytest.approx(1.75)


def test_dead_reckon_uses_fix_closest_to_60s_and_unknown_alt() -> None:
    pts = [
        TrackPoint(lat=LAT0, lon=LON0, alt_ft=None, t=T0 - timedelta(seconds=200)),  # stale-ish
        TrackPoint(lat=off(0, 2)[0], lon=LON0, alt_ft=None, t=T0 - timedelta(seconds=60)),
        TrackPoint(lat=off(0, 3)[0], lon=LON0, alt_ft=None, t=T0),
    ]
    p = cf.dead_reckon(list(reversed(pts)), horizons_min=(1,))[0]  # order does not matter
    assert geo.haversine_mi(p.lat, p.lon, *off(0, 4)) < 0.02  # 1 mi/min north from the 60 s fix
    assert p.alt_ft is None


def test_dead_reckon_needs_enough_history() -> None:
    one = [TrackPoint(lat=LAT0, lon=LON0, alt_ft=1000, t=T0)]
    assert cf.dead_reckon(one) == []
    close = [*one, TrackPoint(lat=LAT0, lon=LON0, alt_ft=1000, t=T0 - timedelta(seconds=10))]
    assert cf.dead_reckon(close) == []
    old = [*one, TrackPoint(lat=LAT0, lon=LON0, alt_ft=1000, t=T0 - timedelta(seconds=400))]
    assert cf.dead_reckon(old) == []
    nan = [*one, TrackPoint(lat=math.nan, lon=LON0, alt_ft=1000, t=T0 - timedelta(seconds=60))]
    assert cf.dead_reckon(nan) == []


def test_dead_reckon_stationary() -> None:
    pts = [
        TrackPoint(lat=LAT0, lon=LON0, alt_ft=500, t=T0 - timedelta(seconds=60)),
        TrackPoint(lat=LAT0, lon=LON0, alt_ft=500, t=T0),
    ]
    p = cf.dead_reckon(pts, (5,))[0]
    assert geo.haversine_mi(p.lat, p.lon, LAT0, LON0) < 1e-9


def test_dr_radius_below_cap_at_lookahead_max() -> None:
    assert cf.dr_radius_mi(th.TRAFFIC_LOOKAHEAD_MAX.value) <= th.CONFLICT_RADIUS_CAP.value
    assert cf.dr_radius_mi(-1) == th.DR_RADIUS_BASE.value


# ------------------------------------------------------------------ hand-calculated CPAs
def test_head_on() -> None:
    # SIM at x = 2m mi east; traffic from x = 24 west at 2 mi/min: they meet at m = 6.
    (c,) = run([track(24, 0, ve=-2.0)])
    assert c.severity == "in_zone"
    assert c.predictor == "dead_reckoning"
    assert abs((c.t_cpa - (T0 + timedelta(minutes=6))).total_seconds()) < 5
    assert c.lateral_mi < 0.05
    assert c.vertical_ft == pytest.approx(0)
    assert c.segment_id == "AAA-BBB"
    assert c.flight_id == "SIM-116" and c.icao24 == "abc123" and c.callsign == "N123AB"


def test_crossing() -> None:
    (c,) = run([track(12, -12, vn=2.0)])  # northbound, crosses x = 12 at m = 6, as the SIM does
    assert c.severity == "in_zone"
    assert abs((c.t_cpa - (T0 + timedelta(minutes=6))).total_seconds()) < 5
    assert c.lateral_mi < 0.05


def test_crossing_behind_is_no_conflict() -> None:
    # crosses x = 40 at m = 6 while the SIM is at x = 12: ~28 mi apart at best
    assert run([track(40, -12, vn=2.0)]) == []


@pytest.mark.parametrize(("offset", "expected"), [(0.9, "in_zone"), (1.1, "near"), (3.1, None)])
def test_parallel_offset_zero_radius(
    monkeypatch: pytest.MonkeyPatch, offset: float, expected: str | None
) -> None:
    zero_dr_radius(monkeypatch)
    got = run([track(0, offset, ve=2.0)])
    if expected is None:
        assert got == []
    else:
        (c,) = got
        assert c.severity == expected
        assert c.lateral_mi == pytest.approx(offset, abs=0.05)  # DR follows a great circle


@pytest.mark.parametrize(("offset", "expected"), [(2.6, "in_zone"), (2.9, "near")])
def test_parallel_offset_with_dr_radius(offset: float, expected: str) -> None:
    # radius at +10 min = 0.25 + 0.15 * 10 = 1.75: in zone iff offset - 1.75 <= 1
    (c,) = run([track(0, offset, ve=2.0)])
    assert c.severity == expected
    assert c.radius_mi == pytest.approx(1.75)


@pytest.mark.parametrize(
    ("alt", "expected", "vert"), [(1900, "in_zone", 400), (2100, "near", 600), (3100, None, 0)]
)
def test_vertical(alt: float, expected: str | None, vert: float) -> None:
    got = run([track(24, 0, ve=-2.0, alt=alt)])
    if expected is None:
        assert got == []  # 1600 ft > 3 x 500 ft
        return
    (c,) = got
    assert c.severity == expected
    assert c.vertical_ft == pytest.approx(vert)


def test_unknown_altitude_assumed_co_altitude() -> None:
    (c,) = run([track(24, 0, ve=-2.0, alt=None)])
    assert c.severity == "in_zone"
    assert c.vertical_ft is None


def test_entry_exit_weighting(monkeypatch: pytest.MonkeyPatch) -> None:
    zero_dr_radius(monkeypatch)
    (plain,) = run([track(0, 1.3, ve=2.0)])
    assert plain.severity == "near" and plain.near_entry_exit is None
    assert plain.zone_lateral_mi == pytest.approx(1.0)
    (weighted,) = run([track(0, 1.3, ve=2.0)], entry_exit={"BBB": off(6, 0), "ZZZ": off(50, 50)})
    assert weighted.severity == "in_zone"
    assert weighted.near_entry_exit == "BBB"
    assert weighted.zone_lateral_mi == pytest.approx(1.5)


def test_entry_exit_picks_nearest(monkeypatch: pytest.MonkeyPatch) -> None:
    zero_dr_radius(monkeypatch)
    (c,) = run([track(0, 1.3, ve=2.0)], entry_exit={"FAR": off(5, 1.5), "NEAR": off(4, 0)})
    assert c.near_entry_exit in {"FAR", "NEAR"}


# ------------------------------------------------------------------ filters
def test_stale_track_sim_track_and_future_fixes_ignored() -> None:
    stale = track(24, 0, ve=-2.0, at=T0 - timedelta(seconds=th.TRAFFIC_MAX_AGE.value + 1))
    assert run([stale]) == []
    assert run([track(24, 0, ve=-2.0, sim=True)]) == []
    future = track(24, 0, ve=-2.0, at=T0 + timedelta(minutes=5))
    assert run([future]) == []  # all fixes after `now`
    assert (
        run([TrafficTrack(icao24="x", sim=False, positions=[], source="OpenSky", observed_at=T0)])
        == []
    )


def test_slightly_old_fix_still_used() -> None:
    old = track(24 - 2, 0, ve=-2.0, at=T0 - timedelta(minutes=1))  # same motion, fix 60 s old
    (c,) = run([old])
    assert c.severity == "in_zone"


def test_flights_filtered() -> None:
    tr = [track(24, 0, ve=-2.0)]
    assert run(tr, [flight(state="held")]) == []
    assert run(tr, [flight(state="landed")]) == []
    assert run(tr, [flight(dep=T0 - timedelta(hours=5))]) == []  # arrived long ago
    assert run(tr, [flight(dep=T0 + timedelta(minutes=30))]) == []  # departs after lookahead
    assert run(tr, []) == []
    no_timings = flight().model_copy(update={"timings": []})
    assert run(tr, [no_timings]) == []


def test_departing_within_lookahead_counts() -> None:
    # SIM departs at +4 min from x = 0; traffic hovering-ish at x = 2 (slow eastbound)
    (c,) = run([track(2, 0, ve=0.1)], [flight(dep=T0 + timedelta(minutes=4))])
    assert c.severity == "in_zone"
    assert c.t_cpa >= T0 + timedelta(minutes=4)


def test_output_sorted_and_one_per_pair() -> None:
    a = track(24, 0, ve=-2.0, icao="aaa111")
    b = track(12, -12, vn=2.0, icao="bbb222")
    c = track(30, 0, ve=-2.0, icao="ccc333")  # meets at m = 7.5
    got = run([c, b, a], [flight(), flight(fid="SIM-101", alt=1500)])
    assert len(got) == 6
    keys = [(x.t_cpa, x.flight_id, x.icao24) for x in got]
    assert keys == sorted(keys)


# ------------------------------------------------------------------ learned model + union
def test_learned_raising_still_gives_dr_alerts() -> None:
    def boom(pts: Sequence[TrackPoint]) -> list[PredictedPoint]:
        raise NotEnoughHistory("too short")

    def other(pts: Sequence[TrackPoint]) -> list[PredictedPoint]:
        raise RuntimeError("corrupt artifact")

    base = run([track(24, 0, ve=-2.0)])
    assert run([track(24, 0, ve=-2.0)], learned=boom) == base
    assert run([track(24, 0, ve=-2.0)], learned=other) == base
    assert base[0].predictor == "dead_reckoning"


def test_learned_only_conflict_counts() -> None:
    far = track(0, 30, ve=2.0)  # DR: 30 mi north, parallel -> nothing
    assert run([far]) == []
    (c,) = run([far], learned=along_sim())
    assert c.predictor == "learned" and c.severity == "in_zone"


def test_dr_only_conflict_counts() -> None:
    (c,) = run([track(24, 0, ve=-2.0)], learned=along_sim(dy=40))
    assert c.predictor == "dead_reckoning" and c.severity == "in_zone"


def test_both_predictors() -> None:
    (c,) = run([track(0, 0.2, ve=2.0)], learned=along_sim())
    assert c.predictor == "both" and c.severity == "in_zone"


def test_learned_raises_severity_over_dr_near(monkeypatch: pytest.MonkeyPatch) -> None:
    zero_dr_radius(monkeypatch)
    (c,) = run([track(0, 2.0, ve=2.0)], learned=along_sim(dy=0.3))
    assert c.severity == "in_zone" and c.predictor == "learned"


def test_learned_empty_or_short_prediction() -> None:
    far = track(0, 30, ve=2.0)
    assert run([far], learned=lambda pts: []) == []

    def to_four_min(pts: Sequence[TrackPoint]) -> list[PredictedPoint]:
        return along_sim()(pts)[:2]  # only +2, +4 min: later steps are DR only

    (c,) = run([far], learned=to_four_min)
    assert c.predictor == "learned"


def test_learned_unknown_altitude_is_co_altitude() -> None:
    far = track(0, 30, ve=2.0, alt=3000)
    (c,) = run([far], learned=along_sim(alt=None))
    assert c.vertical_ft is None and c.severity == "in_zone"


def test_learned_radius_capped_to_near() -> None:
    far = track(0, 30, ve=2.0)
    # 5 mi off with a 10 mi radius: capped in_zone radius 2 -> 5 - 2 = 3 > 1; near cap 4 -> 1 <= 3
    (c,) = run([far], learned=along_sim(dy=5, radius=10))
    assert c.severity == "near" and c.predictor == "learned"
    assert run([far], learned=along_sim(dy=20, radius=10)) == []  # 20 - 4 = 16 > 3


def test_dr_radius_never_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    zero_dr_radius(monkeypatch, base=10.0)
    (c,) = run([track(0, 5, ve=2.0)])
    assert c.severity == "in_zone" and c.predictor == "dead_reckoning"


# ------------------------------------------------------------------ SIM positions
def corridor_lines() -> dict[str, list[tuple[float, float]]]:
    doc = json.loads((REPO / "data" / "corridor" / "segments.geojson").read_text())
    return {
        f["properties"]["id"]: [(float(x), float(y)) for x, y in f["geometry"]["coordinates"]]
        for f in doc["features"]
    }


def wp(lines: dict[str, list[tuple[float, float]]], seg: str, end: int) -> tuple[float, float]:
    lon, lat = lines[seg][end]
    return lat, lon


def near(pos: tuple[float, float, float | None] | None, latlon: tuple[float, float]) -> bool:
    assert pos is not None
    return geo.haversine_mi(pos[0], pos[1], *latlon) < 0.01


def test_sim_position_two_segments_both_directions() -> None:
    lines = corridor_lines()
    tpa, lal, stx = wp(lines, "LAL-TPA", 1), wp(lines, "LAL-TPA", 0), wp(lines, "LAL-STX", 1)
    out = flight(origin="TPA", dest="STX", segs=("LAL-TPA", "LAL-STX"), lines=lines, mph=150)
    t1, t2 = out.timings
    assert near(cf.sim_position(out, lines, t1.enter_at), tpa)
    assert near(cf.sim_position(out, lines, t1.exit_at), lal)
    assert near(cf.sim_position(out, lines, t2.exit_at), stx)
    mid = t1.enter_at + (t1.exit_at - t1.enter_at) / 2
    half = ((tpa[0] + lal[0]) / 2, (tpa[1] + lal[1]) / 2)
    assert near(cf.sim_position(out, lines, mid), half)
    pos = cf.sim_position(out, lines, mid)
    assert pos is not None and pos[2] == 1500

    back = flight(origin="STX", dest="TPA", segs=("LAL-STX", "LAL-TPA"), lines=lines, mph=150)
    b1, b2 = back.timings
    assert near(cf.sim_position(back, lines, b1.enter_at), stx)
    assert near(cf.sim_position(back, lines, b1.exit_at), lal)
    assert near(cf.sim_position(back, lines, b2.exit_at), tpa)
    assert cf.sim_position(back, lines, b1.enter_at - timedelta(seconds=1)) is None
    assert cf.sim_position(back, lines, b2.exit_at + timedelta(seconds=1)) is None


def test_sim_position_orl_routes() -> None:
    lines = corridor_lines()
    mco, ism = wp(lines, "ISM-MCO", 1), wp(lines, "ISM-MCO", 0)
    f = flight(origin="ORL", dest="STX", segs=("ISM-MCO", "ISM-STX"), lines=lines)
    assert near(cf.sim_position(f, lines, f.timings[0].enter_at), mco)
    assert near(cf.sim_position(f, lines, f.timings[0].exit_at), ism)
    # single segment: route ends ORL/SPC map to MCO/MLB
    mlb = wp(lines, "MCO-MLB", 1)
    out = flight(origin="ORL", dest="SPC", segs=("MCO-MLB",), lines=lines)
    assert near(cf.sim_position(out, lines, out.departure_at), mco)
    back = flight(origin="SPC", dest="ORL", segs=("MCO-MLB",), lines=lines)
    assert near(cf.sim_position(back, lines, back.departure_at), mlb)
    tix = flight(origin="ORL", dest="TIX", segs=("MCO-TIX",), lines=lines)
    assert near(cf.sim_position(tix, lines, tix.departure_at), mco)


def test_sim_position_errors() -> None:
    f = flight(origin="XXX", dest="YYY")
    with pytest.raises(ValueError, match="cannot orient"):
        cf.sim_position(f, LINES, T0)
    with pytest.raises(ValueError, match="two points"):
        cf.sim_position(flight(), {"AAA-BBB": [(LON0, LAT0)]}, T0)
    assert cf.sim_position(flight().model_copy(update={"timings": []}), LINES, T0) is None


def test_sim_position_multi_leg_polyline_and_zero_length() -> None:
    lines = {"AAA-BBB": [(LON0, LAT0), (-81.5, LAT0), (-81.0, LAT0)]}
    f = flight(lines=lines)
    t = f.timings[0]
    mid = t.enter_at + (t.exit_at - t.enter_at) * 0.75
    pos = cf.sim_position(f, lines, mid)
    assert pos is not None and pos[1] == pytest.approx(-81.25, abs=1e-3)
    dot = {"AAA-BBB": [(LON0, LAT0), (LON0, LAT0)]}
    p0 = cf.sim_position(flight(lines=dot), dot, T0)
    assert p0 is not None and p0[:2] == (LAT0, LON0)


# ------------------------------------------------------------------ staged close call (demo)
def test_staged_close_call_at_stx_entry() -> None:
    lines = corridor_lines()
    ee_doc = json.loads((REPO / "data" / "corridor" / "entry_exit.geojson").read_text())
    entry_exit = {
        f["properties"]["ident"]: (f["geometry"]["coordinates"][1], f["geometry"]["coordinates"][0])
        for f in ee_doc["features"]
    }
    segs = [(s, polyline_length_mi(lines[s])) for s in ("ISM-MCO", "ISM-STX")]
    probe = segment_timings(segs, T0, 150)
    arrive = T0 + timedelta(minutes=4)
    dep = arrive - (probe[-1].exit_at - T0)
    taxi = flight(
        origin="ORL", dest="STX", segs=("ISM-MCO", "ISM-STX"), lines=lines, mph=150, dep=dep
    )
    assert abs((taxi.timings[-1].exit_at - arrive).total_seconds()) <= 1

    elat, elon = entry_exit["STX"]
    pts = []
    for back_min in (5.0, 1.0, 0.0):  # 150 mph = 2.5 mi/min toward the entry point, due at +4
        lat, lon = geo.destination_point(elat, elon, 225.0, 2.5 * (4.0 + back_min))
        pts.append(TrackPoint(lat=lat, lon=lon, alt_ft=1500, t=T0 - timedelta(minutes=back_min)))
    tr = TrafficTrack(
        icao24="a1b2c3",
        callsign="N123AB",
        sim=False,
        positions=pts,
        source="OpenSky",
        observed_at=T0,
    )
    (c,) = cf.check_conflicts([tr], [taxi], lines, entry_exit, T0)
    assert c.severity == "in_zone"
    assert c.near_entry_exit == "STX"
    assert c.segment_id == "ISM-STX"
    assert T0 + timedelta(minutes=2) <= c.t_cpa <= arrive
    (hit,) = cf.traffic_hits([c], "ISM-STX", T0)
    assert hit.rule_id == "TRAFFIC_IN_ZONE" and hit.color == "red"
    assert "near STX entry" in hit.message


# ------------------------------------------------------------------ rule hits + facts
def conflict(**kw) -> cf.Conflict:  # type: ignore[no-untyped-def]
    base = dict(
        flight_id="SIM-116",
        icao24="a1b2c3",
        callsign="N123AB",
        segment_id="ISM-STX",
        t_cpa=datetime(2026, 6, 18, 14, 32, 10, tzinfo=UTC),
        lateral_mi=0.62,
        vertical_ft=203.0,
        near_entry_exit="STX",
        predictor="dead_reckoning",
        severity="in_zone",
        zone_lateral_mi=1.5,
        radius_mi=0.85,
    )
    base.update(kw)
    return cf.Conflict(**base)  # type: ignore[arg-type]


NOW = datetime(2026, 6, 18, 14, 28, tzinfo=UTC)


def test_traffic_hits_colors_and_message() -> None:
    cs = [
        conflict(),
        conflict(
            severity="near",
            icao24="ffff01",
            callsign=None,
            near_entry_exit=None,
            vertical_ft=None,
            zone_lateral_mi=1.0,
            lateral_mi=6.7,
            radius_mi=4.0,
        ),
        conflict(segment_id="LAL-TPA"),
    ]
    red, yellow = cf.traffic_hits(cs, "ISM-STX", NOW)
    assert red.rule_id == "TRAFFIC_IN_ZONE" and red.color == "red"
    assert red.message == (
        "aircraft N123AB predicted 0.6 mi / 203 ft from SIM-116 near STX entry at 14:32Z "
        "(alert zone 1.5 mi / \u00b1500 ft, team demo setting)"
    )
    assert red.threshold_source == th.ALERT_LATERAL.source == "TEAM DEMO SETTING"
    assert red.fact_ids == [fact_ids.traffic("a1b2c3", NOW, "SIM-116-ISM-STX")]
    assert red.observed == 0.6 and red.threshold == 1.5
    assert yellow.rule_id == "TRAFFIC_NEAR" and yellow.color == "yellow"
    assert yellow.message == (
        "advisory: aircraft ffff01 predicted 6.7 mi / altitude unknown from SIM-116 at 14:32Z "
        "\u2014 within 3\u00d7 the alert zone after 4 mi prediction uncertainty "
        "(team demo setting)"
    )
    assert "safe" not in yellow.message.lower()
    assert cf.traffic_hits(cs, "MCO-MLB", NOW) == []


def _numbers(text: str) -> list[float]:
    return [float(x) for x in re.findall(r"(?<![A-Za-z\d.])\d+(?:\.\d+)?", text)]


def assert_values_cover_text(fact: Fact) -> None:
    text = fact.text
    for ident in (str(fact.values["aircraft"]), str(fact.values["flight_id"])):
        text = text.replace(ident, " ")
    hhmm = str(fact.values["cpa_time_utc"])
    assert hhmm in text
    text = text.replace(hhmm, " ")
    nums = {float(v) for v in fact.values.values() if isinstance(v, float | int)}
    for n in _numbers(text):
        assert n in nums, (n, fact.text, fact.values)


@pytest.mark.parametrize(
    "c",
    [
        conflict(),
        conflict(vertical_ft=None, near_entry_exit=None, callsign="  ", zone_lateral_mi=1.0),
        conflict(severity="near", lateral_mi=6.66, radius_mi=4.0, more_near=2),
        conflict(severity="near", segment_id=None, near_entry_exit=None),
    ],
)
def test_conflict_fact_values_cover_message(c: cf.Conflict) -> None:
    fact = cf.conflict_fact(c, NOW)
    subject = f"{c.flight_id}-{c.segment_id}" if c.segment_id else c.flight_id
    assert fact.id == fact_ids.traffic(c.icao24, NOW, subject)
    assert fact.kind == "traffic" and fact.sim is False and fact.observed_at == NOW
    assert fact.source == "OpenSky Network"
    assert_values_cover_text(fact)
    assert fact.values["minutes_ahead_min"] == 4.2
    assert fact.values["more_aircraft_count"] == float(c.more_near)


def test_conflict_fact_source_and_observed_at() -> None:
    (c,) = run([track(24, 0, ve=-2.0, at=T0 - timedelta(seconds=30))])
    assert c.observed_at == T0 - timedelta(seconds=30) and c.source == "OpenSky"
    f = cf.conflict_fact(c, T0)
    assert f.source == "OpenSky" and f.observed_at == c.observed_at
    assert f.id == fact_ids.traffic("abc123", T0, "SIM-116-AAA-BBB")  # stamped with the cycle
    assert cf.conflict_fact(c, T0, source="adsb.lol").source == "adsb.lol"


# ------------------------------------------------------------------ property tests (rule 3)
coords = st.floats(-30, 30, allow_nan=False)
speeds = st.floats(-4, 4, allow_nan=False)
alts = st.one_of(st.none(), st.floats(500, 3500, allow_nan=False))


@st.composite
def learned_preds(draw: st.DrawFn):  # type: ignore[no-untyped-def]
    mode = draw(st.sampled_from(["ok", "raise", "empty"]))
    pts = [
        (draw(coords), draw(coords), draw(alts), draw(st.floats(0, 20, allow_nan=False)))
        for _ in range(5)
    ]

    def fn(_: Sequence[TrackPoint]) -> list[PredictedPoint]:
        if mode == "raise":
            raise RuntimeError("model failed")
        if mode == "empty":
            return []
        return [
            PredictedPoint(
                lat=off(x, y)[0],
                lon=off(x, y)[1],
                alt_ft=a,
                t=T0 + timedelta(minutes=h),
                radius_mi=r,
            )
            for h, (x, y, a, r) in zip((2, 4, 6, 8, 10), pts, strict=True)
        ]

    return fn


@settings(max_examples=80, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    tracks=st.lists(st.tuples(coords, coords, speeds, speeds, alts), min_size=1, max_size=3),
    learned=learned_preds(),
)
def test_learned_never_reduces_conflicts(tracks, learned) -> None:  # type: ignore[no-untyped-def]
    trs = [track(x, y, ve, vn, alt=a, icao=f"t{i}") for i, (x, y, ve, vn, a) in enumerate(tracks)]
    flights = [flight(), flight(fid="SIM-117", alt=2500, dep=T0 - timedelta(minutes=3))]
    dr = {(c.flight_id, c.icao24, c.segment_id): c for c in run(trs, flights)}
    both = {(c.flight_id, c.icao24, c.segment_id): c for c in run(trs, flights, learned=learned)}
    for key, c in dr.items():
        assert key in both
        assert cf._SEV_RANK[both[key].severity] >= cf._SEV_RANK[c.severity]


@settings(max_examples=80, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    tracks=st.lists(st.tuples(coords, coords, speeds, speeds, alts), min_size=1, max_size=3),
    dep_min=st.integers(-8, 4),
)
def test_lookahead_from_zero_never_loses_or_softens_a_conflict(tracks, dep_min) -> None:  # type: ignore[no-untyped-def]
    """Checking from now (lookahead min 0) finds every pair the old 2-minute start found, at
    least as severe: widening the window can only add alerts (rule 3 spirit)."""
    from unittest import mock

    trs = [track(x, y, ve, vn, alt=a, icao=f"t{i}") for i, (x, y, ve, vn, a) in enumerate(tracks)]
    flights = [
        flight(dep=T0 + timedelta(minutes=dep_min), lines=LINES3, segs=SEGS3, dest="DDD"),
        flight(fid="SIM-117", alt=2500, lines=LINES3, segs=SEGS3, dest="DDD"),
    ]
    with mock.patch.object(th, "TRAFFIC_LOOKAHEAD_MIN", Threshold(0, "min", th.TEAM)):
        from_now = {(c.flight_id, c.icao24): c for c in run(trs, flights, lines=LINES3)}
    with mock.patch.object(th, "TRAFFIC_LOOKAHEAD_MIN", Threshold(2, "min", th.TEAM)):
        from_two = {(c.flight_id, c.icao24): c for c in run(trs, flights, lines=LINES3)}
    for key, c in from_two.items():
        assert key in from_now
        assert cf._SEV_RANK[from_now[key].severity] >= cf._SEV_RANK[c.severity]


def worst_on(conflicts: Sequence[cf.Conflict], seg: str) -> int:
    return SEVERITY[worst(*(h.color for h in cf.traffic_hits(conflicts, seg, T0)))]


@settings(max_examples=80, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    tracks=st.lists(st.tuples(coords, coords, speeds, speeds, alts), min_size=1, max_size=3),
    learned=learned_preds(),
    dep_min=st.integers(-8, 4),
)
def test_learned_never_lowers_any_segment(tracks, learned, dep_min) -> None:  # type: ignore[no-untyped-def]
    """Rule 3 per segment on a 3-segment flight: the learned model can never move a hit off a
    segment or lower a segment's traffic color."""
    trs = [track(x, y, ve, vn, alt=a, icao=f"t{i}") for i, (x, y, ve, vn, a) in enumerate(tracks)]
    flights = [
        flight(dep=T0 + timedelta(minutes=dep_min), lines=LINES3, segs=SEGS3, dest="DDD"),
        flight(fid="SIM-117", alt=2500, lines=LINES3, segs=SEGS3, dest="DDD"),
    ]
    dr = run(trs, flights, lines=LINES3)
    both = run(trs, flights, lines=LINES3, learned=learned)
    for seg in SEGS3:
        assert worst_on(both, seg) >= worst_on(dr, seg)


sev = st.sampled_from(["near", "in_zone"])


@given(a=st.lists(sev, max_size=5), b=st.lists(sev, max_size=5))
def test_traffic_hits_monotone(a: list[str], b: list[str]) -> None:
    small = [conflict(severity=s, icao24=f"a{i}") for i, s in enumerate(a)]
    big = small + [conflict(severity=s, icao24=f"b{i}") for i, s in enumerate(b)]
    c_small = worst(*(h.color for h in cf.traffic_hits(small, "ISM-STX", NOW)))
    c_big = worst(*(h.color for h in cf.traffic_hits(big, "ISM-STX", NOW)))
    assert SEVERITY[c_big] >= SEVERITY[c_small]
    # through the rules engine: traffic hits only ever raise the segment color
    base = evaluate_segment(inputs())
    seg_small = evaluate_segment(inputs(traffic_hits=cf.traffic_hits(small, "ISM-STX", NOW)))
    seg_big = evaluate_segment(inputs(traffic_hits=cf.traffic_hits(big, "ISM-STX", NOW)))
    assert SEVERITY[seg_small.color] >= SEVERITY[base.color]
    assert SEVERITY[seg_big.color] >= SEVERITY[seg_small.color]


def test_conflict_fact_ids_are_distinct_per_flight() -> None:
    from datetime import UTC, datetime

    from skycheck.core import fact_ids

    t = datetime(2026, 6, 18, 18, 30, tzinfo=UTC)
    a = fact_ids.traffic("abc123", t, "SIM-116")
    b = fact_ids.traffic("abc123", t, "SIM-117")
    assert a != b and a.startswith(fact_ids.traffic("abc123", t))


# ------------------------------------------------------------------ safety-review fixes
def test_learned_cannot_move_dr_hit_off_its_segment() -> None:
    """Repro of the review BLOCK: hovering aircraft, DR in_zone on AAA-BBB, learned in_zone
    later on CCC-DDD. Both segments must stay red."""
    f = flight(lines=LINES3, segs=SEGS3, dest="DDD")
    hover = track(4, 0)  # two fixes, zero velocity: held at x = 4 mi (SIM passes at +2 min)
    dr = run([hover], [f], lines=LINES3)
    assert worst_on(dr, "AAA-BBB") == 2
    assert worst_on(dr, "CCC-DDD") == 0

    def later(pts: Sequence[TrackPoint]) -> list[PredictedPoint]:
        out = []
        for h in (2, 4, 6, 8, 10):
            lat, lon = off(16.0 if h >= 8 else 40.0, 0)  # on the taxi at +8 min (x = 16)
            out.append(
                PredictedPoint(
                    lat=lat, lon=lon, alt_ft=1500, t=T0 + timedelta(minutes=h), radius_mi=0.5
                )
            )
        return out

    both = run([hover], [f], lines=LINES3, learned=later)
    assert worst_on(both, "AAA-BBB") == 2  # the DR hit stays on its segment
    assert worst_on(both, "CCC-DDD") == 2  # and the learned one is added
    segs = [c.segment_id for c in both]
    assert segs == sorted(segs, key=lambda s: SEGS3.index(s or ""))  # deterministic, by t_cpa
    preds = {c.segment_id: c.predictor for c in both}
    assert preds["AAA-BBB"] == "dead_reckoning"


def test_interval_spanning_two_segments_counts_for_both() -> None:
    f = flight(lines=LINES3, segs=SEGS3, dest="DDD")  # leaves AAA-BBB at ~2.9 min
    got = run([track(5.9, 0)], [f], lines=LINES3)  # hovering on the BBB waypoint
    assert {c.segment_id for c in got if c.severity == "in_zone"} >= {"AAA-BBB", "BBB-CCC"}


def test_dr_lookback_covers_traffic_max_age() -> None:
    assert th.DR_LOOKBACK.unit == "s" and th.TRAFFIC_MAX_AGE.unit == "s"
    assert th.DR_LOOKBACK.value >= th.TRAFFIC_MAX_AGE.value


def single_fix(x: float, y: float, *, age_s: float = 0, alt: float | None = 1500) -> TrafficTrack:
    lat, lon = off(x, y)
    t = T0 - timedelta(seconds=age_s)
    return TrafficTrack(
        icao24="solo01",
        callsign=None,
        sim=False,
        source="OpenSky",
        positions=[TrackPoint(lat=lat, lon=lon, alt_ft=alt, t=t)],
        observed_at=t,
    )


def test_single_fresh_fix_is_checked() -> None:
    (c,) = run([single_fix(8, 0.3)])  # 0.3 mi off the path, the SIM passes at +4 min
    assert SEVERITY_RANK[c.severity] >= 1
    assert c.severity == "in_zone" and c.predictor == "dead_reckoning"
    assert run([single_fix(8, 30)]) == []  # far away: nothing


def test_single_old_fix_capped_to_near() -> None:
    # 5 mi off the path, fix 300 s old: radius 2 mi/min x 7+ min, capped 2 (in) / 4 (near)
    (c,) = run([single_fix(8, 5, age_s=300)])
    assert c.severity == "near" and c.radius_mi == th.CONFLICT_NEAR_RADIUS_CAP.value


def test_fixes_310s_apart_hovering_on_path() -> None:
    lat, lon = off(8, 0)
    pts = [TrackPoint(lat=lat, lon=lon, alt_ft=1500, t=T0 - timedelta(seconds=s)) for s in (310, 0)]
    tr = TrafficTrack(icao24="hov310", sim=False, positions=pts, source="OpenSky", observed_at=T0)
    (c,) = run([tr])
    assert c.severity == "in_zone"


def test_fixes_too_far_apart_fall_back_to_hold() -> None:
    lat, lon = off(8, 0)
    far = off(60, 60)
    pts = [
        TrackPoint(lat=far[0], lon=far[1], alt_ft=1500, t=T0 - timedelta(seconds=500)),
        TrackPoint(lat=lat, lon=lon, alt_ft=1500, t=T0),
    ]
    assert cf.dead_reckon(pts) == []
    tr = TrafficTrack(icao24="gap500", sim=False, positions=pts, source="OpenSky", observed_at=T0)
    (c,) = run([tr])
    assert c.severity == "in_zone"


@pytest.mark.parametrize(("cross_min", "expected"), [(5.78, "in_zone"), (5.5, "near")])
def test_vertical_minimum_over_the_lateral_window(
    monkeypatch: pytest.MonkeyPatch, cross_min: float, expected: str
) -> None:
    """Head-on (closing 4 mi/min, lateral CPA at +6 min, inside the 1-mi zone for +/-15 s) with
    the aircraft descending 2400 ft/min through the taxi's 1500 ft at `cross_min`. Crossing at
    5.78 min (13 s before CPA) leaves 528 ft at the lateral CPA (> 500: "near" if judged only
    there) but 0 ft inside the in-zone window, so it is in_zone."""
    zero_dr_radius(monkeypatch)
    alt0 = 1500 + 2400 * cross_min
    (c,) = run([track(24, 0, ve=-2.0, alt=alt0, climb=-2400)])
    assert c.severity == expected
    if expected == "in_zone":
        assert c.vertical_ft == pytest.approx(0, abs=1)


def test_vertical_crossing_just_outside_window_is_near(monkeypatch: pytest.MonkeyPatch) -> None:
    zero_dr_radius(monkeypatch)
    # crosses 1500 ft 30 s before lateral CPA: 600 ft at the in-zone window edge (15 s before),
    # so not in_zone; the 3-mi near window (+/-45 s) contains the crossing, so near at 0 ft
    (c,) = run([track(24, 0, ve=-2.0, alt=1500 + 2400 * 5.5, climb=-2400)])
    assert c.severity == "near" and c.vertical_ft == pytest.approx(0, abs=1)


def test_within_and_min_abs_helpers() -> None:
    assert cf._within((0.5, 0.0), (0.0, 0.0), 1.0) == (0.0, 1.0)  # no relative motion
    assert cf._within((2.0, 0.0), (0.0, 0.0), 1.0) is None
    assert cf._within((5.0, 5.0), (1.0, 0.0), 1.0) is None  # never within
    assert cf._within((-10.0, 0.0), (1.0, 0.0), 1.0) is None  # reaches it only after s = 1
    lo, hi = cf._within((-2.0, 0.0), (4.0, 0.0), 1.0) or (9.0, 9.0)
    assert (lo, hi) == pytest.approx((0.25, 0.75))
    assert cf._min_abs(100.0, -100.0, 0.0, 1.0) == 0.0
    assert cf._min_abs(100.0, 300.0, 0.5, 1.0) == pytest.approx(200.0)


def test_near_hits_collapse_per_flight_and_segment(monkeypatch: pytest.MonkeyPatch) -> None:
    zero_dr_radius(monkeypatch)
    trs = [track(0, y, ve=2.0, icao=f"n{i}", callsign=None) for i, y in enumerate((2.5, 1.5, 2.0))]
    got = run(trs)
    assert [c.severity for c in got] == ["near"] * 3
    (hit,) = cf.traffic_hits(got, "AAA-BBB", T0)
    assert hit.rule_id == "TRAFFIC_NEAR" and hit.color == "yellow"
    assert hit.message.startswith("advisory: aircraft n1 predicted 1.5 mi")
    assert hit.message.endswith("; and 2 more aircraft near SIM-116 on this segment")
    lead = next(c for c in got if c.icao24 == "n1")
    fact = cf.conflict_fact(lead, T0)
    assert hit.fact_ids == [fact.id] and fact.text == hit.message
    assert fact.values["more_aircraft_count"] == 2.0
    assert_values_cover_text(fact)
    # a second flight gets its own near hit; an in_zone is never collapsed
    two = run(trs + [track(0, 0.2, ve=2.0, icao="z9")], [flight(), flight(fid="SIM-117")])
    hits = cf.traffic_hits(two, "AAA-BBB", T0)
    assert sorted(h.rule_id for h in hits) == ["TRAFFIC_IN_ZONE"] * 2 + ["TRAFFIC_NEAR"] * 2


SEVERITY_RANK = {"near": 1, "in_zone": 2}


def test_close_pass_in_the_next_two_minutes_is_caught() -> None:
    # M7 eval finding (ADR 0009): a pass inside now..2 min used to fall before the window.
    # SIM at x = 2m mi; traffic at x = 4 westbound at 2 mi/min: they meet at m = 1.
    (c,) = run([track(4, 0, ve=-2.0)])
    assert c.severity == "in_zone"
    assert abs((c.t_cpa - (T0 + timedelta(minutes=1))).total_seconds()) < 5


def test_aircraft_in_zone_right_now_is_caught() -> None:
    (c,) = run([track(0.2, 0)])  # stationary, 0.2 mi from the SIM taxi at T0
    assert c.severity == "in_zone"
    assert c.t_cpa <= T0 + timedelta(minutes=1)


def test_lookahead_window_starts_now() -> None:
    times = cf._lookahead_times(T0)
    assert times[0] == T0 and times[-1] == T0 + timedelta(minutes=10)
