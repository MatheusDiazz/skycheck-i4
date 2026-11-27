"""M6/M7 traffic layer: parsing, rate limits, coverage gap, tracks, SIM taxis, conflicts, alerts.

No network: the demo-day replay pack (adsb.lol traffic, 18 Jun 2026) and synthetic snapshots.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx

from skycheck.alerts import compute_alerts
from skycheck.clock import FixedClock
from skycheck.config import REPO_ROOT
from skycheck.contracts import CycleResult, FeedStatus, TrackPoint
from skycheck.core import thresholds as th
from skycheck.cycle import load_segment_lines, run_cycle, traffic_down_hits
from skycheck.ingest.aviationweather import BBOX
from skycheck.ingest.opensky import STATES_URL
from skycheck.ingest.source import FeedResult, RawRecord
from skycheck.ingest.sources import LiveSource, ReplaySource
from skycheck.ingest.traffic import (
    build_tracks,
    cautious_predictions,
    in_box,
    traffic_label,
    trajectory_predictor,
)

DATA = REPO_ROOT / "data"
PACK = DATA / "fixtures" / "demo-day" / "recordings"
AT = datetime(2026, 6, 18, 18, 30, tzinfo=UTC)


@pytest.fixture(scope="module")
def demo() -> CycleResult:
    src = ReplaySource(PACK, data_dir=DATA)
    return run_cycle(
        src, FixedClock(AT), data_dir=DATA, source_kind="replay", replay_date="2026-06-18"
    )


# ------------------------------------------------------------------ OpenSky rate limits
@respx.mock
def test_opensky_429_reports_retry_after_and_never_crashes() -> None:
    respx.get(STATES_URL).mock(
        return_value=httpx.Response(429, headers={"X-Rate-Limit-Retry-After-Seconds": "120"})
    )
    src = LiveSource(FixedClock(AT), data_dir=DATA)
    res = src.fetch("traffic", AT)
    assert not res.ok and res.error == "rate limited, retry after 120 s"
    again = src.opensky.fetch()  # gated: no new request until Retry-After has passed
    assert not again.ok and "rate limited, retry after" in (again.error or "")
    assert respx.calls.call_count == 1


# ------------------------------------------------------------------ coverage gap vs down
def _fs(age: float | None, *, ok: bool = True, stale: bool = False) -> list[FeedStatus]:
    return [
        FeedStatus(
            feed="traffic",
            ok=ok,
            last_success_at=AT,
            age_s=age,
            stale=stale,
            error=None if ok else "boom",
        )
    ]


def test_fresh_traffic_has_no_feed_hit() -> None:
    assert traffic_down_hits(_fs(60), AT) == ([], None)


def test_old_snapshot_is_a_yellow_coverage_gap() -> None:
    hits, err = traffic_down_hits(_fs(th.TRAFFIC_GAP_AGE.value + 30), AT)
    assert [(h.rule_id, h.color) for h in hits] == [("TRAFFIC_COVERAGE_GAP", "yellow")]
    assert hits[0].threshold_source == "TEAM DEMO SETTING"
    assert err and "gap in traffic coverage" in err


def test_down_or_stale_traffic_stays_red_no_data() -> None:
    for fs in (_fs(None, ok=False, stale=True), _fs(400, stale=True)):
        hits, _ = traffic_down_hits(fs, AT)
        assert [(h.rule_id, h.color) for h in hits] == [("NO_DATA", "red")]
    assert traffic_down_hits([], AT)[0][0].rule_id == "NO_DATA"  # no status at all


# ------------------------------------------------------------------ tracks from replay
def test_tracks_are_filtered_bounded_and_have_history(demo: CycleResult) -> None:
    real = [t for t in demo.traffic if not t.sim]
    assert 0 < len(real) <= th.TRAFFIC_MAX_TRACKS.value
    for t in real:
        last = t.positions[-1]
        assert in_box(last.lat, last.lon)
        assert last.alt_ft is None or last.alt_ft <= th.TRAFFIC_MAX_ALT_FT.value
        assert last.t <= AT
        span = (last.t - t.positions[0].t).total_seconds()
        assert span <= th.TRAFFIC_HISTORY_S.value and len(t.positions) <= 7
        assert "adsb.lol" in t.source
    assert max(len(t.positions) for t in real) > 1  # built from several snapshots
    assert any(t.predicted for t in real)


def test_track_payload_is_bounded_when_the_sky_is_busy() -> None:
    n = int(th.TRAFFIC_MAX_TRACKS.value) + 50
    t = int(AT.timestamp())
    recs = [
        RawRecord(
            "traffic",
            f"traffic:{i:06x}:{t}",
            AT,
            json.dumps(
                [f"{i:06x}", "X", "US", t, t, -81.5, 28.0 + i * 1e-4, 300.0, False, 60.0, 90.0]
                + [0.0, None, None, "1200", False, 0]
            ),
        )
        for i in range(n)
    ]
    res = FeedResult("traffic", True, AT, recs)
    assert len(build_tracks([res], AT)) == th.TRAFFIC_MAX_TRACKS.value


def _vec(icao: str, lat: float, lon: float, alt_m: float | None, t: datetime, ground: bool = False):
    ts = int(t.timestamp())
    return [
        icao,
        "N1",
        "US",
        ts,
        ts,
        lon,
        lat,
        alt_m,
        ground,
        60.0,
        90.0,
        0.0,
        None,
        None,
        "1",
        0,
        0,
    ]


def _snap(at: datetime, *vectors: list) -> FeedResult:  # type: ignore[type-arg]
    recs = [
        RawRecord("traffic", f"traffic:{v[0]}:{int(at.timestamp())}", at, json.dumps(v))
        for v in vectors
    ]
    return FeedResult("traffic", True, at, recs)


def test_filters_ground_high_outside_and_future() -> None:
    now = AT
    snaps = [
        _snap(
            now,
            _vec("aaaaaa", 28.0, -81.5, 600.0, now),  # kept
            _vec("bbbbbb", 28.0, -81.5, 600.0, now, ground=True),  # on the ground
            _vec("cccccc", 28.0, -81.5, 9000.0, now),  # ~29,500 ft
            _vec("dddddd", 40.0, -81.5, 600.0, now),  # outside the box
            _vec("eeeeee", 28.0, -81.5, 600.0, now + timedelta(minutes=2)),  # future fix
            _vec("ffffff", 28.0, -81.5, None, now),  # altitude unknown: kept (cautious)
        ),
    ]
    assert {t.icao24 for t in build_tracks(snaps, now)} == {"aaaaaa", "ffffff"}


def test_history_comes_from_earlier_snapshots_and_old_fixes_drop() -> None:
    snaps = [
        _snap(
            AT - timedelta(minutes=8),
            _vec("aaaaaa", 28.0, -81.60, 600.0, AT - timedelta(minutes=8)),
        ),
        _snap(
            AT - timedelta(minutes=2),
            _vec("aaaaaa", 28.0, -81.55, 600.0, AT - timedelta(minutes=2)),
        ),
        _snap(AT, _vec("aaaaaa", 28.0, -81.50, 600.0, AT)),
    ]
    (track,) = build_tracks(snaps, AT)
    assert [p.lon for p in track.positions] == [-81.55, -81.50]  # the 8-min-old fix is out


def test_live_history_comes_from_the_previous_result(demo: CycleResult) -> None:
    prev = [t for t in demo.traffic if not t.sim][:3]
    now = AT + timedelta(minutes=5)
    cur = [_vec(t.icao24, t.positions[-1].lat, t.positions[-1].lon, 300.0, now) for t in prev]
    out = build_tracks([_snap(now, *cur)], now, previous=prev)
    assert all(len(t.positions) >= 2 for t in out)


# ------------------------------------------------------------------ predictions
def test_missing_trajectory_model_means_no_predictor_not_a_crash(tmp_path: Path) -> None:
    assert trajectory_predictor(tmp_path / "nothing-here") is None


def test_failing_learned_model_leaves_dead_reckoning() -> None:
    def boom(points: list[TrackPoint]):  # type: ignore[no-untyped-def]
        raise RuntimeError("model exploded")

    snaps = [
        _snap(
            AT - timedelta(seconds=60),
            _vec("aaaaaa", 28.0, -81.60, 300.0, AT - timedelta(seconds=60)),
        ),
        _snap(AT, _vec("aaaaaa", 28.0, -81.59, 300.0, AT)),
    ]
    (track,) = build_tracks(snaps, AT, predictor=boom)
    assert len(track.predicted) == 5 and max(p.radius_mi for p in track.predicted) < 2.0


def test_cautious_predictions_keep_the_larger_radius_per_time() -> None:
    from skycheck.contracts import PredictedPoint

    t = AT + timedelta(minutes=2)
    dr = PredictedPoint(lat=1, lon=1, alt_ft=None, t=t, radius_mi=0.5)
    ml = PredictedPoint(lat=2, lon=2, alt_ft=None, t=t, radius_mi=5.0)
    assert cautious_predictions([ml], [dr]) == [ml]
    assert cautious_predictions([], [dr]) == [dr]
    assert cautious_predictions([dr], [ml]) == [ml]


# ------------------------------------------------------------------ SIM taxis
def test_sim_taxis_are_sim_true_and_sit_on_the_corridor(demo: CycleResult) -> None:
    sims = [t for t in demo.traffic if t.sim]
    assert sims, "a SIM flight is airborne at 18:30Z on the demo day"
    lines = load_segment_lines(DATA)
    from skycheck.core.geo import point_to_polyline_mi

    ids = {d.flight.id for d in demo.flights if d.flight.state == "airborne"}
    for t in sims:
        assert t.icao24 in ids and t.callsign == t.icao24
        assert t.source == "SkyCheck SIM schedule" and t.predicted == []
        p = t.positions[0]
        assert p.t == AT and 1000 <= (p.alt_ft or 0) <= 3000
        assert min(point_to_polyline_mi(p.lat, p.lon, ln) for ln in lines.values()) < 0.1
    assert not any(t.sim for t in demo.traffic if t.source != "SkyCheck SIM schedule")


# ------------------------------------------------------------------ labels, stations, layers
def test_traffic_label_per_source() -> None:
    t = datetime(2026, 6, 18, 18, 30, tzinfo=UTC)
    adsb = "archive:adsb.lol/globe_history/v2026.06.18-planes-readsb-prod-0#reconstructed"
    assert (
        traffic_label("replay", adsb, t)
        == "traffic recorded 18 Jun 2026 (adsb.lol globe_history, © adsb.lol contributors, ODbL)"
    )
    assert traffic_label("replay", "https://opensky-network.org/api/states/all", t) == (
        "traffic recorded 18 Jun 2026 (OpenSky Network)"
    )
    assert traffic_label("live", None, t) == "OpenSky Network (live)"
    assert traffic_label("replay", None, None) is None


def test_cycle_label_for_demo_pack(demo: CycleResult) -> None:
    assert demo.traffic_label and demo.traffic_label.startswith("traffic recorded 18 Jun 2026")
    assert "ODbL" in demo.traffic_label


def test_every_station_has_a_position(demo: CycleResult) -> None:
    assert demo.stations and all(s.lat is not None and s.lon is not None for s in demo.stations)
    south, west, north, east = BBOX
    assert all(south - 1 <= (s.lat or 0) <= north + 1 for s in demo.stations)


# ------------------------------------------------------------------ determinism
def test_two_cycles_at_the_same_replay_time_are_identical(demo: CycleResult) -> None:
    src = ReplaySource(PACK, data_dir=DATA)
    again = run_cycle(
        src, FixedClock(AT), data_dir=DATA, source_kind="replay", replay_date="2026-06-18"
    )
    assert again.model_dump_json() == demo.model_dump_json()


# ------------------------------------------------------------------ conflicts wired in (M7)
def test_conflicts_raise_segments_and_flights_with_cited_facts(demo: CycleResult) -> None:
    ids = {f.id for f in demo.facts}
    hits = [
        (s.segment_id, h) for s in demo.statuses for h in s.hits if h.rule_id.startswith("TRAFFIC_")
    ]
    assert hits, "the demo day has traffic near a SIM flight at 18:30Z"
    for seg, h in hits:
        assert h.rule_id in ("TRAFFIC_IN_ZONE", "TRAFFIC_NEAR")
        assert set(h.fact_ids) <= ids
        st = next(s for s in demo.statuses if s.segment_id == seg)
        assert st.traffic_color == ("red" if h.rule_id == "TRAFFIC_IN_ZONE" else st.traffic_color)
        assert st.color != "green"
    traffic_facts = [f for f in demo.facts if f.kind == "traffic"]
    assert traffic_facts and all(f.sim for f in traffic_facts)
    # the flight meets the conflict on its own ETA status, and its status reflects it
    flight_hits = [
        (d, h)
        for d in demo.flights
        for st in d.statuses_at_eta
        for h in st.hits
        if h.rule_id.startswith("TRAFFIC_")
    ]
    assert flight_hits
    for d, h in flight_hits:
        assert set(h.fact_ids) <= {f.id for f in d.facts}
        assert d.flight.status != "green"
        assert d.flight.id in h.fact_ids[0]  # the fact id names the flight


def test_traffic_alerts_once_per_pair_and_episode(demo: CycleResult) -> None:
    alerts = [a for a in compute_alerts(None, demo, {}, {}) if a.kind == "traffic"]
    zone = {
        (f.values["flight_id"], f.values["icao24"])
        for f in demo.facts
        if f.kind == "traffic" and f.values.get("severity") == "in_zone"
    }
    assert len(alerts) == len(zone)
    ids = {f.id for f in demo.facts}
    for a in alerts:
        assert a.sim is True and a.flight_id and a.fact_ids and set(a.fact_ids) <= ids
        assert "traffic recorded 18 Jun 2026" in a.message
    # the same episode in the next cycle does not alert again
    assert not [a for a in compute_alerts(demo, demo, {}, {}) if a.kind == "traffic"]


def test_traffic_down_is_red_and_has_no_tracks_from_the_feed() -> None:
    src = ReplaySource(PACK, data_dir=DATA)
    src.disable("traffic")
    res = run_cycle(
        src, FixedClock(AT), data_dir=DATA, source_kind="replay", replay_date="2026-06-18"
    )
    assert {s.traffic_color for s in res.statuses} == {"red"}
    assert all(t.sim for t in res.traffic)  # SIM taxis only; never a drawn "empty sky"
    assert not [a for a in compute_alerts(None, res, {}, {}) if a.kind == "traffic"]


# ------------------------------------------------------------------ safety review (M6/M7)
def _run_demo() -> CycleResult:
    src = ReplaySource(PACK, data_dir=DATA)
    return run_cycle(
        src, FixedClock(AT), data_dir=DATA, source_kind="replay", replay_date="2026-06-18"
    )


def _all_traffic_red(res: CycleResult) -> None:
    assert {s.traffic_color for s in res.statuses} == {"red"}
    assert all(any(h.rule_id == "NO_DATA" for h in s.hits) for s in res.statuses)
    assert {d.flight.status for d in res.flights} <= {"red"}


def test_track_building_failure_is_red_not_an_empty_sky(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: object, **_k: object) -> object:
        raise OSError("listing failed")

    monkeypatch.setattr(ReplaySource, "traffic_history", boom)
    _all_traffic_red(_run_demo())


def test_conflict_check_failure_is_red(monkeypatch: pytest.MonkeyPatch) -> None:
    import skycheck.cycle as cyc

    def boom(*_a: object, **_k: object) -> object:
        raise RuntimeError("bad geometry")

    monkeypatch.setattr(cyc.conflict, "check_conflicts", boom)
    _all_traffic_red(_run_demo())


def test_reaged_traffic_in_the_gap_band_turns_yellow(demo: CycleResult) -> None:
    from skycheck.cycle import reage_result

    fs = next(f for f in demo.feeds if f.feed == "traffic")
    assert fs.ok and fs.last_success_at is not None
    age0 = (demo.valid_at - fs.last_success_at).total_seconds()
    wall = demo.written_at + timedelta(seconds=th.TRAFFIC_GAP_AGE.value + 60 - age0)
    out = reage_result(demo, wall)
    for s in out.statuses:
        assert s.traffic_color in ("yellow", "red")
        assert any(h.rule_id in ("TRAFFIC_COVERAGE_GAP", "TRAFFIC_IN_ZONE") for h in s.hits) or (
            s.traffic_color == "red"
        )
    assert any(h.rule_id == "TRAFFIC_COVERAGE_GAP" for s in out.statuses for h in s.hits), (
        "a snapshot past TRAFFIC_GAP_AGE must show the coverage gap"
    )


def test_reaged_red_after_a_cycle_time_gap_cites_a_fact_that_says_so() -> None:
    from skycheck.cycle import reage_result

    src = ReplaySource(PACK, data_dir=DATA)
    res = run_cycle(
        src, FixedClock(AT), data_dir=DATA, source_kind="replay", replay_date="2026-06-18"
    )
    fs = next(f for f in res.feeds if f.feed == "traffic")
    assert fs.last_success_at is not None
    age0 = (res.valid_at - fs.last_success_at).total_seconds()
    late = reage_result(
        res, res.written_at + timedelta(seconds=th.TRAFFIC_MAX_AGE.value + 60 - age0)
    )
    facts = {f.id: f for f in late.facts}
    hits = [h for s in late.statuses for h in s.hits if h.rule_id == "NO_DATA"]
    assert hits
    for h in hits:
        for fid in h.fact_ids:
            assert "too old" in facts[fid].text
