"""core/freshness.py: missing or stale data is red NO_DATA (safety rule 2)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from skycheck.config import REPO_ROOT
from skycheck.contracts import (
    SEVERITY,
    FeedName,
    FeedStatus,
    RuleHit,
    SegmentInfo,
    SegmentStatus,
    StationObs,
)
from skycheck.core import thresholds as th
from skycheck.core.freshness import (
    WEATHER_FEEDS,
    feed_hits,
    segment_freshness,
    serve_statuses,
    station_hits,
)
from skycheck.cycle import load_segments
from skycheck.ingest.obs import parse_visibility_mi

NOW = datetime(2026, 6, 18, 19, 30, tzinfo=UTC)
STX = SegmentInfo(segment_id="ISM-STX", stations=["KLAL", "KGIF", "KBOW"], borrowed_station=True)
ALL_FEEDS: tuple[FeedName, ...] = (*WEATHER_FEEDS, "traffic", "airspace")


def obs(icao: str = "KLAL", age_min: float = 10, **over: Any) -> StationObs:
    fields: dict[str, Any] = {
        "icao": icao,
        "missing": False,
        "observed_at": NOW - timedelta(minutes=age_min),
        "visibility_mi": 10.0,
        "ceiling_ft": 2500,
        "sky_reported": True,
        "present_weather": [],
        "raw_ref": f"metar:{icao}:x",
    }
    fields.update(over)
    return StationObs(**fields)


def feed(name: FeedName, *, ok: bool = True, stale: bool = False, age_s: float = 60) -> FeedStatus:
    return FeedStatus(
        feed=name,
        ok=ok,
        last_success_at=NOW - timedelta(seconds=age_s),
        age_s=age_s,
        stale=stale or not ok,
        error=None if ok else "HTTP 503",
    )


def fresh_feeds() -> list[FeedStatus]:
    return [feed(f) for f in ALL_FEEDS]


def fresh_stx() -> list[StationObs]:
    return [obs(s) for s in STX.stations]


def rules(hits: Any) -> set[str]:
    return {h.rule_id for h in hits}


# ---------------------------------------------------------------- station level
def test_fresh_complete_metar_has_no_hits() -> None:
    assert station_hits("KLAL", obs(), at=NOW) == []


def test_absent_station_is_no_data() -> None:
    (hit,) = station_hits("KLAL", None, at=NOW)
    assert (hit.rule_id, hit.color) == ("NO_DATA", "red")
    assert "KLAL" in hit.message


def test_missing_flag_from_ingest_is_no_data() -> None:
    (hit,) = station_hits("KLAL", StationObs(icao="KLAL", missing=True), at=NOW)
    assert hit.rule_id == "NO_DATA"


def test_observation_for_another_station_is_no_data() -> None:
    (hit,) = station_hits("KLAL", obs("KGIF"), at=NOW)
    assert "KGIF" in hit.message


@pytest.mark.parametrize(
    ("age_min", "red"),
    [(0, False), (89, False), (90, False), (90.02, True), (91, True), (24 * 60, True)],
)
def test_metar_age_boundary_is_90_min(age_min: float, red: bool) -> None:
    hits = station_hits("KLAL", obs(age_min=age_min), at=NOW)
    assert bool(hits) is red
    if red:
        (hit,) = hits
        assert hit.threshold == th.METAR_MAX_AGE.value
        assert hit.threshold_source == th.METAR_MAX_AGE.source
        assert "limit 90 min" in hit.message


def test_metar_age_uses_the_given_time_not_the_wall_clock() -> None:
    old = obs(age_min=10)
    assert station_hits("KLAL", old, at=NOW) == []
    assert station_hits("KLAL", old, at=NOW + timedelta(hours=2))  # replay moved on


def test_small_future_jitter_is_fresh_but_far_future_is_no_data() -> None:
    assert station_hits("KLAL", obs(age_min=-th.FUTURE_AGE_TOLERANCE_S / 60), at=NOW) == []
    (hit,) = station_hits("KLAL", obs(age_min=-10), at=NOW)
    assert "600 s in the future, tolerance 5 s" in hit.message
    assert (hit.observed, hit.threshold) == (600, th.FUTURE_AGE_TOLERANCE.value)
    assert hit.threshold_source == th.FUTURE_AGE_TOLERANCE.source


@pytest.mark.parametrize("raw", ["M", "", None, "garbage"])
def test_missing_or_M_visibility_is_no_data(raw: Any) -> None:
    vis = parse_visibility_mi(raw)  # the real ingest parser: "M" -> None
    assert vis is None
    (hit,) = station_hits("KLAL", obs(visibility_mi=vis), at=NOW)
    assert "visibility" in hit.message


def test_nan_visibility_is_no_data() -> None:
    (hit,) = station_hits("KLAL", obs(visibility_mi=float("nan")), at=NOW)
    assert "visibility" in hit.message


def test_missing_sky_condition_is_no_data() -> None:
    (hit,) = station_hits("KLAL", obs(sky_reported=False, ceiling_ft=None), at=NOW)
    assert "sky condition" in hit.message


def test_clear_sky_is_reported_not_missing() -> None:
    # CLR/SKC: ingest sets sky_reported=True with no ceiling. That is NOT missing data.
    assert station_hits("KLAL", obs(sky_reported=True, ceiling_ft=None), at=NOW) == []


def test_metar_without_time_is_no_data() -> None:
    (hit,) = station_hits("KLAL", obs(observed_at=None), at=NOW)
    assert "time" in hit.message


def test_stale_and_incomplete_reports_every_problem() -> None:
    hits = station_hits("KLAL", obs(age_min=120, visibility_mi=None, sky_reported=False), at=NOW)
    assert len(hits) == 3
    assert all(h.rule_id == "NO_DATA" and h.color == "red" for h in hits)


def test_naive_time_is_rejected() -> None:
    with pytest.raises(ValueError):
        station_hits("KLAL", obs(), at=NOW.replace(tzinfo=None))


# ---------------------------------------------------------------- feed level
def test_fresh_feeds_have_no_hits() -> None:
    assert feed_hits(fresh_feeds(), at=NOW) == []


@pytest.mark.parametrize("name", WEATHER_FEEDS)
def test_each_failed_weather_feed_is_no_data(name: FeedName) -> None:
    feeds = [feed(f, ok=f != name) for f in ALL_FEEDS]
    (hit,) = feed_hits(feeds, at=NOW)
    assert hit.rule_id == "NO_DATA" and name in hit.message and "HTTP 503" in hit.message


@pytest.mark.parametrize("name", WEATHER_FEEDS)
def test_each_stale_weather_feed_is_no_data(name: FeedName) -> None:
    feeds = [feed(f, stale=f == name, age_s=1200 if f == name else 60) for f in ALL_FEEDS]
    (hit,) = feed_hits(feeds, at=NOW)
    assert "20 min old, limit 15 min" in hit.message
    assert hit.observed == 20 and hit.threshold == 15
    assert hit.threshold_source == th.FEED_FETCH_MAX_AGE.source


def test_absent_weather_feed_is_no_data() -> None:
    feeds = [f for f in fresh_feeds() if f.feed != "metar"]
    (hit,) = feed_hits(feeds, at=NOW)
    assert "metar" in hit.message and "no status" in hit.message


def test_duplicate_feed_status_is_no_data() -> None:
    (hit,) = feed_hits([*fresh_feeds(), feed("metar", ok=False)], at=NOW)
    assert "conflicting" in hit.message


def test_traffic_and_airspace_do_not_color_weather() -> None:
    feeds = [feed(f, ok=f not in ("traffic", "airspace")) for f in ALL_FEEDS]
    assert feed_hits(feeds, at=NOW) == []


def test_traffic_can_be_required_explicitly() -> None:
    feeds = [feed(f, stale=f == "traffic", age_s=400 if f == "traffic" else 60) for f in ALL_FEEDS]
    (hit,) = feed_hits(feeds, at=NOW, required=("traffic",))
    assert hit.threshold_source == th.TRAFFIC_MAX_AGE.source


def test_naive_observation_time_is_no_data() -> None:
    (hit,) = station_hits("KLAL", obs(observed_at=NOW.replace(tzinfo=None)), at=NOW)
    assert "time" in hit.message


# Safety review M2: the upstream `stale` flag / `age_s` must never make a feed fresher.
def _feed_raw(name: FeedName, **over: Any) -> FeedStatus:
    fields: dict[str, Any] = {
        "feed": name,
        "ok": True,
        "stale": False,
        "last_success_at": NOW - timedelta(seconds=60),
        "age_s": 60.0,
    }
    fields.update(over)
    return FeedStatus(**fields)


def _with(name: FeedName, bad: FeedStatus) -> list[FeedStatus]:
    return [bad if f == name else feed(f) for f in ALL_FEEDS]


@pytest.mark.parametrize("name", WEATHER_FEEDS)
def test_feed_without_last_success_is_no_data_even_if_flagged_fresh(name: FeedName) -> None:
    bad = _feed_raw(name, last_success_at=None, age_s=None)
    (hit,) = feed_hits(_with(name, bad), at=NOW)
    assert "no valid last-success time" in hit.message


def test_feed_three_days_old_is_no_data_even_if_flagged_fresh() -> None:
    old = NOW - timedelta(days=3)
    bad = _feed_raw("metar", last_success_at=old, age_s=60.0)  # lying age_s too
    (hit,) = feed_hits(_with("metar", bad), at=NOW)
    assert hit.observed == 3 * 24 * 60


def test_feed_upstream_age_older_than_timestamp_wins() -> None:
    bad = _feed_raw("metar", age_s=3600.0)  # timestamp says 1 min, age_s says 60 min
    (hit,) = feed_hits(_with("metar", bad), at=NOW)
    assert hit.observed == 60


def test_feed_nan_age_is_no_data() -> None:
    bad = _feed_raw("metar", age_s=float("nan"))
    assert feed_hits(_with("metar", bad), at=NOW)


def test_feed_naive_last_success_is_no_data() -> None:
    bad = _feed_raw("metar", last_success_at=(NOW - timedelta(minutes=1)).replace(tzinfo=None))
    assert feed_hits(_with("metar", bad), at=NOW)


def test_feed_far_future_last_success_is_no_data_small_jitter_is_fresh() -> None:
    jitter = _feed_raw("metar", last_success_at=NOW + timedelta(seconds=3), age_s=None)
    assert feed_hits(_with("metar", jitter), at=NOW) == []
    future = _feed_raw("metar", last_success_at=NOW + timedelta(minutes=5), age_s=None)
    assert feed_hits(_with("metar", future), at=NOW)


@pytest.mark.parametrize(
    ("name", "limit"),
    [("metar", th.feed_max_age_s("metar")), ("traffic", th.feed_max_age_s("traffic"))],
)
def test_feed_age_boundary(name: FeedName, limit: float) -> None:
    def at_age(s: float) -> list[FeedStatus]:
        return [_feed_raw(name, last_success_at=NOW - timedelta(seconds=s), age_s=None)]

    assert feed_hits(at_age(limit), at=NOW, required=(name,)) == []
    assert feed_hits(at_age(limit + 1), at=NOW, required=(name,))


def test_stale_flag_alone_still_counts() -> None:
    assert feed_hits(_with("metar", _feed_raw("metar", stale=True)), at=NOW)


def test_empty_required_feeds_is_rejected() -> None:
    with pytest.raises(ValueError):
        feed_hits([], at=NOW, required=())
    with pytest.raises(ValueError):
        feed_hits(fresh_feeds(), at=NOW.replace(tzinfo=None))


# ---------------------------------------------------------------- segment level
def test_fresh_segment_is_ok() -> None:
    result = segment_freshness(STX, fresh_stx(), fresh_feeds(), at=NOW)
    assert result.ok and result.hits == () and result.missing_stations == ()


@pytest.mark.parametrize("bad", STX.stations)
def test_one_stale_station_of_several_makes_segment_no_data(bad: str) -> None:
    stations = [obs(s, age_min=120 if s == bad else 10) for s in STX.stations]
    result = segment_freshness(STX, stations, fresh_feeds(), at=NOW)
    assert not result.ok
    assert result.missing_stations == (bad,)
    assert rules(result.hits) == {"NO_DATA"}


def test_demo_step_5_lakeland_stations_disabled() -> None:
    stations = [StationObs(icao=s, missing=True) for s in STX.stations]
    result = segment_freshness(STX, stations, fresh_feeds(), at=NOW)
    assert result.missing_stations == ("KLAL", "KGIF", "KBOW")
    assert len(result.hits) == 3


def test_station_absent_from_list_is_missing() -> None:
    result = segment_freshness(STX, fresh_stx()[:2], fresh_feeds(), at=NOW)
    assert result.missing_stations == ("KBOW",)


def test_only_non_assigned_stations_means_all_missing() -> None:
    result = segment_freshness(STX, [obs("KTPA"), obs("KMCO")], fresh_feeds(), at=NOW)
    assert result.missing_stations == tuple(STX.stations)


def test_conflicting_observations_for_one_station_are_no_data() -> None:
    stations = [*fresh_stx(), obs("KLAL", visibility_mi=1.0)]
    result = segment_freshness(STX, stations, fresh_feeds(), at=NOW)
    assert result.missing_stations == ("KLAL",)
    assert "conflicting" in result.hits[0].message


def test_identical_duplicate_observation_is_fine() -> None:
    stations = [*fresh_stx(), obs("KLAL")]
    assert segment_freshness(STX, stations, fresh_feeds(), at=NOW).ok


def test_failed_metar_feed_makes_segment_red_even_with_old_obs_present() -> None:
    feeds = [feed(f, ok=f != "metar") for f in ALL_FEEDS]
    result = segment_freshness(STX, fresh_stx(), feeds, at=NOW)
    assert not result.ok
    assert result.missing_stations == ()  # feed-level, not station-level
    assert any("metar feed failed" in h.message for h in result.hits)


def test_segment_without_stations_is_no_data() -> None:
    empty = SegmentInfo.model_construct(segment_id="LAL-TPA", stations=[], borrowed_station=False)
    result = segment_freshness(empty, [], fresh_feeds(), at=NOW)
    assert not result.ok


@pytest.mark.parametrize("name", WEATHER_FEEDS)
def test_unplugging_each_weather_feed_turns_every_corridor_segment_red(name: FeedName) -> None:
    segments = load_segments(REPO_ROOT / "data")
    stations = [obs(s) for s in {s for seg in segments for s in seg.stations}]
    feeds = [feed(f, ok=f != name) for f in ALL_FEEDS]
    for seg in segments:
        assert not segment_freshness(seg, stations, feeds, at=NOW).ok, seg.segment_id


# ---------------------------------------------------------------- properties
station_obs = st.builds(
    StationObs,
    icao=st.sampled_from(STX.stations),
    missing=st.booleans(),
    observed_at=st.none()
    | st.datetimes(
        min_value=datetime(2026, 6, 17), max_value=datetime(2026, 6, 19), timezones=st.just(UTC)
    ),
    visibility_mi=st.none() | st.floats(allow_nan=True, allow_infinity=True),
    ceiling_ft=st.none() | st.integers(0, 20000),
    sky_reported=st.booleans(),
)


@given(st.lists(station_obs, max_size=6))
def test_every_hit_is_red_no_data_and_matches_missing(stations: list[StationObs]) -> None:
    result = segment_freshness(STX, stations, fresh_feeds(), at=NOW)
    assert all(h.rule_id == "NO_DATA" and h.color == "red" for h in result.hits)
    assert set(result.missing_stations) <= set(STX.stations)
    assert bool(result.missing_stations) == bool(result.hits)  # feeds are fresh here


@given(st.lists(station_obs, max_size=6), st.lists(station_obs, max_size=3))
def test_adding_observations_never_fixes_a_missing_station(
    base: list[StationObs], extra: list[StationObs]
) -> None:
    before = segment_freshness(STX, base, fresh_feeds(), at=NOW)
    after = segment_freshness(STX, base + extra, fresh_feeds(), at=NOW)
    # Extra evidence can only resolve a station that had NO observation at all; a bad
    # report for a station is never hidden by another report for the same station.
    present = {o.icao for o in base}
    assert {s for s in before.missing_stations if s in present} <= set(after.missing_stations)


feed_status = st.builds(
    FeedStatus,
    feed=st.sampled_from(ALL_FEEDS),
    ok=st.booleans(),
    last_success_at=st.none()
    | st.datetimes(
        min_value=datetime(2026, 6, 18, 18),
        max_value=datetime(2026, 6, 18, 21),
        timezones=st.just(UTC),
    ),
    age_s=st.none() | st.floats(allow_nan=True, allow_infinity=True),
    stale=st.booleans(),
)


def _feed_bad(name: FeedName, feeds: list[FeedStatus]) -> bool:
    found = [f for f in feeds if f.feed == name]
    if len(found) != 1:
        return True
    f = found[0]
    if not f.ok or f.stale or f.last_success_at is None:
        return True
    age = (NOW - f.last_success_at).total_seconds()
    return age > th.feed_max_age_s(name) or age < -th.FUTURE_AGE_TOLERANCE_S


@given(st.lists(feed_status, max_size=10))
def test_any_bad_required_feed_gives_red_no_data(feeds: list[FeedStatus]) -> None:
    hits = feed_hits(feeds, at=NOW)
    assert all(h.rule_id == "NO_DATA" and h.color == "red" for h in hits)
    if any(_feed_bad(n, feeds) for n in WEATHER_FEEDS):
        assert hits


# ---------------------------------------------------------------- serve_statuses (API side)


_SERVE_SEG = SegmentInfo(segment_id="LAL-TPA", stations=["KLAL", "KTPA"])
_SERVE_KW = {
    "stations": [obs("KLAL"), obs("KTPA")],
    "data_now": NOW,
    "valid_at": NOW,
}
_ALL_FEEDS: tuple[FeedName, ...] = (
    "metar",
    "taf",
    "pirep",
    "cwa",
    "gairmet",
    "traffic",
    "airspace",
)


def _base_status(weather: str, traffic: str) -> SegmentStatus:
    hits = [
        RuleHit(
            rule_id="NO_PREDICTION",
            color="yellow",
            message="no forecast model yet",
            threshold_source=th.SPEC,
        )
    ]
    if weather == "red":
        hits.append(
            RuleHit(rule_id="VIS_LT_3", color="red", message="vis", threshold_source=th.SPEC)
        )
    w = "red" if weather == "red" else "yellow"
    return SegmentStatus(
        segment_id="LAL-TPA",
        valid_at=NOW,
        color="red" if "red" in (w, traffic) else "yellow",
        weather_color=w,
        traffic_color=traffic,
        hits=hits,
        p_below_limits=None,  # type: ignore[arg-type]
        stations=["KLAL", "KTPA"],
    )


@given(
    weather=st.sampled_from(["yellow", "red"]),
    traffic=st.sampled_from(["yellow", "red"]),
    stale=st.dictionaries(st.sampled_from(_ALL_FEEDS), st.booleans()),
)
def test_serving_never_lowers_severity(weather: str, traffic: str, stale: dict[str, bool]) -> None:
    base = _base_status(weather, traffic)
    feeds = [
        FeedStatus(
            feed=f, ok=not s, last_success_at=NOW, age_s=0.0, stale=s, error="x" if s else None
        )
        for f, s in stale.items()
    ]
    [served] = serve_statuses([_SERVE_SEG], [base], feeds, **_SERVE_KW)  # type: ignore[arg-type]
    assert SEVERITY[served.color] >= SEVERITY[base.color]
    assert SEVERITY[served.weather_color] >= SEVERITY[base.weather_color]
    assert SEVERITY[served.traffic_color] >= SEVERITY[base.traffic_color]
    assert all(h in served.hits for h in base.hits)
    weather_ok = all(
        f in stale and not stale[f] for f in ("metar", "taf", "pirep", "cwa", "gairmet")
    )
    assert (served.weather_color == base.weather_color) or not weather_ok
    if not ("traffic" in stale and not stale["traffic"]):
        assert served.traffic_color == "red"


def test_duplicate_or_missing_stored_status_is_red() -> None:
    base = _base_status("yellow", "yellow")
    feeds = [
        FeedStatus(feed=f, ok=True, last_success_at=NOW, age_s=0.0, stale=False) for f in _ALL_FEEDS
    ]
    assert serve_statuses([_SERVE_SEG], [base], feeds, **_SERVE_KW) == [base]  # type: ignore[arg-type]
    for stored in ([], [base, base]):
        [st_] = serve_statuses([_SERVE_SEG], stored, feeds, **_SERVE_KW)  # type: ignore[arg-type]
        assert st_.color == "red" and st_.missing_stations == ["KLAL", "KTPA"]
        assert st_.valid_at == NOW


def _fresh_feeds() -> list[FeedStatus]:
    return [feed(f) for f in _ALL_FEEDS]


def test_metar_crossing_90_min_while_served_turns_segment_red() -> None:
    base = _base_status("yellow", "yellow")
    stations = [obs("KLAL", age_min=89), obs("KTPA", age_min=10)]
    at_cycle = serve_statuses(
        [_SERVE_SEG], [base], _fresh_feeds(), stations=stations, data_now=NOW, valid_at=NOW
    )
    assert at_cycle == [base]
    [later] = serve_statuses(
        [_SERVE_SEG],
        [base],
        _fresh_feeds(),
        stations=stations,
        data_now=NOW + timedelta(minutes=2),
        valid_at=NOW,
    )
    assert later.color == "red" and later.weather_color == "red"
    assert later.missing_stations == ["KLAL"]
    assert any("KLAL METAR is 91 min old" in h.message for h in later.hits)


def test_serving_without_station_observations_is_red() -> None:
    base = _base_status("yellow", "yellow")
    [served] = serve_statuses([_SERVE_SEG], [base], _fresh_feeds(), data_now=NOW, valid_at=NOW)
    assert served.color == "red" and served.missing_stations == ["KLAL", "KTPA"]


def test_already_missing_station_keeps_its_stored_reason() -> None:
    base = _base_status("red", "yellow")
    no_data = RuleHit(
        rule_id="NO_DATA", color="red", message="no data from KLAL", threshold_source=th.SPEC
    )
    base = SegmentStatus.model_validate(
        {
            **base.model_dump(mode="python"),
            "missing_stations": ["KLAL"],
            "hits": [*base.hits, no_data],
        }
    )
    [served] = serve_statuses(
        [_SERVE_SEG], [base], _fresh_feeds(), stations=[obs("KTPA")], data_now=NOW, valid_at=NOW
    )
    assert served == base


def test_feed_limit_only_widens_traffic_in_replay() -> None:
    assert th.feed_max_age_s("traffic") == 360
    assert th.feed_max_age_s("traffic", "live") == 360
    assert th.feed_max_age_s("traffic", "replay") == 576
    assert th.feed_max_age_s("traffic", "bogus") == 360  # unknown mode -> strict
    assert th.feed_max_age_s("metar", "replay") == th.feed_max_age_s("metar") == 900
    assert th.REPLAY_TRAFFIC_ALLOWANCE.source == "TEAM DEMO SETTING"
    assert th.feed_limit_text("traffic") == "6 min"
    assert "replay recording allowance" in th.feed_limit_text("traffic", "replay")
    assert th.feed_limit_text("metar", "replay") == "15 min"


@given(age=st.floats(min_value=0, max_value=2000, allow_nan=False))
def test_replay_traffic_is_never_stricter_and_live_never_looser(age: float) -> None:
    f = FeedStatus(feed="traffic", ok=True, last_success_at=NOW, age_s=age, stale=False)
    live = feed_hits([f], at=NOW, required=("traffic",))
    replay = feed_hits([f], at=NOW, required=("traffic",), source="replay")
    assert bool(live) == (age > 360)
    assert bool(replay) == (age > 576)
