"""run_cycle with a fake Source: failures are explicit, nothing ever looks like "fine"."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from skycheck.clock import FixedClock
from skycheck.config import REPO_ROOT
from skycheck.contracts import FeedName
from skycheck.cycle import (
    CorridorGeometry,
    assigned_stations,
    load_geometry,
    load_segments,
    run_cycle,
)
from skycheck.ingest import aviationweather
from skycheck.ingest.obs import parse_visibility_mi
from skycheck.ingest.source import FeedResult, RawRecord
from skycheck.ingest.sources import LiveSource

DATA = REPO_ROOT / "data"
NOW = datetime(2026, 11, 26, 8, 0, tzinfo=UTC)
SEGMENTS = load_segments(DATA)
STATIONS = assigned_stations(SEGMENTS)


def metar(icao: str, at: datetime = NOW, **over: Any) -> RawRecord:
    body: dict[str, Any] = {
        "icaoId": icao,
        "visib": "10+",
        "clouds": [{"cover": "BKN", "base": 2500}, {"cover": "OVC", "base": 4000}],
        "wxString": "-RA BR",
        "rawOb": f"METAR {icao} 260753Z 10SM BKN025 OVC040",
    }
    body.update(over)
    ref = f"metar:{icao}:{at:%Y%m%d%H%M}Z"
    return RawRecord("metar", ref, at, json.dumps(body))


class FakeSource:
    def __init__(self, stations: list[str] | None = None) -> None:
        self.metar_records = [metar(s) for s in (STATIONS if stations is None else stations)]
        self.cwa_records: list[RawRecord] = []  # empty answer = no CWA issued
        self.failing: dict[str, str] = {}
        self.raising: set[str] = set()
        self.fetched_at: datetime | None = None

    def fetch(self, feed: FeedName, at: datetime) -> FeedResult:
        if feed in self.raising:
            raise RuntimeError("boom")
        if feed in self.failing:
            return FeedResult(feed, ok=False, fetched_at=at, error=self.failing[feed])
        if feed == "metar":
            recs = self.metar_records
        elif feed == "cwa":
            recs = self.cwa_records
        else:
            recs = [RawRecord(feed, f"{feed}:x", at, "{}")]
        return FeedResult(feed, ok=True, fetched_at=self.fetched_at or at, records=recs)

    def disable(self, name: str) -> None: ...

    def enable(self, name: str) -> None: ...


def cycle(
    src: FakeSource, now: datetime = NOW, previous: Any = None, source_kind: Any = "live"
) -> Any:
    """Live (strict limits) unless a test asks for replay (ADR 0006 traffic allowance)."""
    return run_cycle(src, FixedClock(now), SEGMENTS, previous, source_kind=source_kind)


def test_all_ok() -> None:
    res = cycle(FakeSource())
    assert all(f.ok and not f.stale and f.error is None for f in res.feeds)
    assert len(res.feeds) == 7
    assert [s.icao for s in res.stations] == STATIONS
    assert not any(s.missing for s in res.stations)
    obs = res.stations[0]
    assert obs.visibility_mi == 10 and obs.ceiling_ft == 2500 and obs.sky_reported
    assert obs.present_weather == ["-RA", "BR"] and obs.raw_ref == f"metar:{obs.icao}:202611260800Z"
    assert obs.raw_text and obs.age_s == 0
    assert [st.segment_id for st in res.statuses] == [seg.segment_id for seg in res.segments]
    assert {s.segment_id for s in res.segments} == {
        "LAL-TPA",
        "LAL-STX",
        "ISM-STX",
        "ISM-MCO",
        "MCO-MLB",
        "MCO-TIX",
    }
    assert next(s for s in res.segments if s.segment_id == "LAL-STX").borrowed_station


def test_one_station_missing() -> None:
    res = cycle(FakeSource([s for s in STATIONS if s != "KGIF"]))
    missing = [s.icao for s in res.stations if s.missing]
    assert missing == ["KGIF"]
    assert next(s for s in res.stations if s.icao == "KGIF").visibility_mi is None


def test_foreign_only_answer_makes_every_assigned_station_missing() -> None:
    res = cycle(FakeSource(["KJFK", "KSFO"]))
    assert len(res.stations) == len(STATIONS)
    assert all(s.missing for s in res.stations)
    assert all(s.icao not in {"KJFK", "KSFO"} for s in res.stations)


def test_feed_exception_is_a_failure_and_stations_missing() -> None:
    src = FakeSource()
    src.raising.add("metar")
    res = cycle(src)
    metar_status = next(f for f in res.feeds if f.feed == "metar")
    assert (
        not metar_status.ok and metar_status.stale and "RuntimeError" in (metar_status.error or "")
    )
    assert all(s.missing for s in res.stations)
    assert next(f for f in res.feeds if f.feed == "taf").ok  # other feeds unaffected


def test_failed_feed_result_marks_stations_missing() -> None:
    src = FakeSource()
    src.failing["metar"] = "HTTP 503"
    res = cycle(src)
    assert all(s.missing for s in res.stations)
    assert next(f for f in res.feeds if f.feed == "metar").error == "HTTP 503"


def test_last_success_carried_over_and_goes_stale_after_15_min() -> None:
    first = cycle(FakeSource())
    src = FakeSource()
    src.failing["traffic"] = "OpenSky 429"
    soon = cycle(src, NOW + timedelta(minutes=5), first)
    t = next(f for f in soon.feeds if f.feed == "traffic")
    assert t.last_success_at == NOW and t.age_s == 300 and not t.ok and t.stale  # not ok -> stale
    later = cycle(src, NOW + timedelta(minutes=16), soon)  # carried over a second time
    t2 = next(f for f in later.feeds if f.feed == "traffic")
    assert t2.last_success_at == NOW and t2.age_s == 960 and t2.stale


def test_ok_feed_with_old_snapshot_is_stale_only_past_15_min() -> None:
    src = FakeSource()
    src.fetched_at = NOW - timedelta(minutes=15)
    assert not next(f for f in cycle(src).feeds if f.feed == "taf").stale
    src.fetched_at = NOW - timedelta(minutes=15, seconds=1)
    assert next(f for f in cycle(src).feeds if f.feed == "taf").stale


def test_never_succeeded_has_no_last_success() -> None:
    src = FakeSource()
    src.failing["cwa"] = "down"
    cwa = next(f for f in cycle(src).feeds if f.feed == "cwa")
    assert cwa.last_success_at is None and cwa.age_s is None and cwa.stale


@pytest.mark.parametrize(
    ("over", "vis", "ceiling", "sky"),
    [
        ({"visib": "M"}, None, 2500, True),
        ({"visib": None}, None, 2500, True),
        ({"visib": "1 1/2"}, 1.5, 2500, True),
        ({"clouds": [{"cover": "CLR", "base": None}]}, 10.0, None, True),  # CLR is not missing
        ({"clouds": None}, 10.0, None, False),
        ({"clouds": []}, 10.0, None, False),
        ({"clouds": [{"cover": "OVC", "base": None}]}, 10.0, None, False),
        ({"clouds": [{"cover": "VV", "base": 100}]}, 10.0, 100, True),
        ({"clouds": [{"cover": "FEW", "base": 900}]}, 10.0, None, True),
    ],
)
def test_metar_field_parsing(
    over: dict[str, Any], vis: float | None, ceiling: int | None, sky: bool
) -> None:
    src = FakeSource([])
    src.metar_records = [metar("KLAL", **over)]
    obs = next(s for s in cycle(src).stations if s.icao == "KLAL")
    assert (obs.missing, obs.visibility_mi, obs.ceiling_ft, obs.sky_reported) == (
        False,
        vis,
        ceiling,
        sky,
    )


def test_unparseable_metar_payload_is_missing_but_keeps_evidence() -> None:
    src = FakeSource([])
    src.metar_records = [RawRecord("metar", "metar:KLAL:202611260800Z", NOW, "<html>oops")]
    obs = next(s for s in cycle(src).stations if s.icao == "KLAL")
    assert (
        obs.missing and obs.raw_ref == "metar:KLAL:202611260800Z" and obs.raw_text == "<html>oops"
    )


def test_newest_metar_wins_and_age_is_computed() -> None:
    src = FakeSource([])
    src.metar_records = [
        metar("KLAL", NOW - timedelta(minutes=50), visib="1"),
        metar("KLAL", NOW - timedelta(minutes=10), visib="5"),
    ]
    obs = next(s for s in cycle(src).stations if s.icao == "KLAL")
    assert obs.visibility_mi == 5 and obs.age_s == 600


def test_visibility_parser_edges() -> None:
    assert parse_visibility_mi(True) is None
    assert parse_visibility_mi(-1) is None
    assert parse_visibility_mi("M1/4") == 0.25
    assert parse_visibility_mi("6+") == 6
    assert parse_visibility_mi("abc") is None
    assert parse_visibility_mi({}) is None


def test_aviationweather_stations_equal_union_in_stations_json(tmp_path: Path) -> None:
    doc = json.loads((DATA / "corridor" / "stations.json").read_text())
    union = {s for seg in doc["segments"].values() for s in seg["stations"]}
    assert set(aviationweather.STATIONS) == union


def _traffic(age_s: float, now: datetime = NOW) -> Any:
    src = FakeSource()
    src.fetched_at = now - timedelta(seconds=age_s)
    return next(f for f in cycle(src, now).feeds if f.feed == "traffic")


def test_traffic_uses_the_360s_limit_other_feeds_15_min() -> None:
    assert not _traffic(359).stale
    assert _traffic(361).stale
    src = FakeSource()
    src.fetched_at = NOW - timedelta(seconds=361)
    assert not next(f for f in cycle(src).feeds if f.feed == "metar").stale


def test_future_last_success_is_stale_small_skew_clamped() -> None:
    skew = _traffic(-3)
    assert skew.age_s == 0 and not skew.stale
    edge = _traffic(-5)
    assert edge.age_s == 0 and not edge.stale
    future = _traffic(-6)
    assert future.stale and future.age_s is not None and future.age_s < 0


def test_metar_from_the_future_is_ignored() -> None:
    src = FakeSource([])
    src.metar_records = [
        metar("KLAL", NOW + timedelta(minutes=10), visib="1"),
        metar("KLAL", NOW - timedelta(minutes=10), visib="7"),
    ]
    assert next(s for s in cycle(src).stations if s.icao == "KLAL").visibility_mi == 7
    src.metar_records = [metar("KLAL", NOW + timedelta(minutes=10))]
    assert next(s for s in cycle(src).stations if s.icao == "KLAL").missing


@pytest.mark.parametrize("cover", ["FEW", "SCT"])
def test_few_sct_without_base_is_not_a_reported_sky(cover: str) -> None:
    src = FakeSource([])
    src.metar_records = [metar("KLAL", clouds=[{"cover": cover, "base": None}])]
    assert not next(s for s in cycle(src).stations if s.icao == "KLAL").sky_reported


def test_reader_clock_behind_writer_cannot_hide_age() -> None:
    from skycheck.cycle import reage

    res = cycle(FakeSource(), NOW)
    behind = reage(res, res.written_at - timedelta(seconds=200))
    assert all(f.stale for f in behind)
    jitter = reage(res, res.written_at - timedelta(seconds=2))
    assert not any(f.stale for f in jitter)


# ---------------------------------------------------------------- M2: segment statuses


def _status(res: Any, seg_id: str) -> Any:
    return next(st for st in res.statuses if st.segment_id == seg_id)


def _station_no_data(st: Any, icao: str) -> bool:
    return any(h.rule_id == "NO_DATA" and icao in h.message for h in st.hits)


def test_every_segment_gets_a_status_and_none_is_green_before_m5() -> None:
    res = cycle(FakeSource())
    assert len(res.statuses) == len(res.segments)
    for st in res.statuses:
        assert st.color != "green"
        assert st.p_below_limits is None
        assert any(h.rule_id == "NO_PREDICTION" for h in st.hits)
        assert st.missing_stations == []
        assert st.traffic_color == "yellow"
        assert any(h.rule_id == "TRAFFIC_COVERAGE_GAP" for h in st.hits)
        # All feeds fine, no TS anywhere: best is yellow (BKN025 ceiling, NO_PREDICTION)
        assert st.weather_color == "yellow"
        assert not any(h.rule_id in {"NO_DATA", "TS_WITHIN_20"} for h in st.hits)


def test_borrowed_flag_and_stations_flow_into_status() -> None:
    st = _status(cycle(FakeSource()), "LAL-STX")
    assert st.borrowed_station and sorted(st.stations) == ["KBOW", "KGIF", "KLAL"]


def test_one_missing_station_reds_only_its_segments() -> None:
    res = cycle(FakeSource([s for s in STATIONS if s != "KGIF"]))
    for seg in res.segments:
        st = _status(res, seg.segment_id)
        if "KGIF" in seg.stations:
            assert st.color == "red" and st.missing_stations == ["KGIF"]
            assert _station_no_data(st, "KGIF")
        else:
            assert st.missing_stations == [] and not _station_no_data(st, "KGIF")


def test_one_stale_station_of_several_is_no_data() -> None:
    src = FakeSource()
    src.metar_records = [
        metar(s, NOW - timedelta(minutes=91)) if s == "KBOW" else metar(s) for s in STATIONS
    ]
    st = _status(cycle(src), "LAL-STX")
    assert st.color == "red" and st.missing_stations == ["KBOW"]
    assert any(h.rule_id == "NO_DATA" and "KBOW METAR is 91 min old" in h.message for h in st.hits)


def test_90_min_old_metar_is_still_usable() -> None:
    src = FakeSource()
    src.metar_records = [
        metar(s, NOW - timedelta(minutes=90)) if s == "KBOW" else metar(s) for s in STATIONS
    ]
    assert _status(cycle(src), "LAL-STX").missing_stations == []


@pytest.mark.parametrize("over", [{"visib": "M"}, {"clouds": None}])
def test_missing_visibility_or_sky_is_no_data(over: dict[str, Any]) -> None:
    src = FakeSource()
    src.metar_records = [metar(s, **over) if s == "KTPA" else metar(s) for s in STATIONS]
    res = cycle(src)
    st = _status(res, "LAL-TPA")
    assert st.color == "red" and st.missing_stations == ["KTPA"]
    assert _status(res, "ISM-MCO").missing_stations == []


@pytest.mark.parametrize("feed", ["metar", "taf", "pirep", "cwa", "gairmet"])
def test_unplugging_a_weather_feed_reds_every_segment(feed: str) -> None:
    src = FakeSource()
    src.failing[feed] = "HTTP 503"
    res = cycle(src)
    for st in res.statuses:
        assert st.color == "red" and st.weather_color == "red"
        assert any(h.rule_id == "NO_DATA" and f"{feed} feed failed" in h.message for h in st.hits)
    if feed == "metar":
        assert all(sorted(st.missing_stations) == sorted(st.stations) for st in res.statuses)


def test_traffic_feed_down_makes_traffic_red_no_data() -> None:
    src = FakeSource()
    src.failing["traffic"] = "OpenSky 429"
    for st in cycle(src).statuses:
        assert st.traffic_color == "red" and st.color == "red"
        assert any(h.rule_id == "NO_DATA" and "traffic feed" in h.message for h in st.hits)
        assert not any(h.rule_id == "TRAFFIC_COVERAGE_GAP" for h in st.hits)


def test_stale_traffic_is_red_past_360_s() -> None:
    src = FakeSource()
    src.fetched_at = NOW - timedelta(seconds=360)  # exactly at the limit: still fresh
    assert {st.traffic_color for st in cycle(src).statuses} == {"yellow"}
    src.fetched_at = NOW - timedelta(seconds=361)  # weather feeds still fresh (< 15 min)
    for st in cycle(src).statuses:
        assert st.traffic_color == "red"
        assert any(h.rule_id == "NO_DATA" and "traffic feed is" in h.message for h in st.hits)
        assert not any(h.rule_id == "TRAFFIC_COVERAGE_GAP" for h in st.hits)


def test_ok_but_stale_weather_feeds_red_every_segment() -> None:
    src = FakeSource()
    src.fetched_at = NOW - timedelta(minutes=16)
    for st in cycle(src).statuses:
        assert st.weather_color == "red"
        for feed in ("metar", "taf", "pirep", "cwa", "gairmet"):
            assert any(f"{feed} feed is 16 min old" in h.message for h in st.hits)


def test_contract_revalidation_failure_is_red_no_data(monkeypatch: pytest.MonkeyPatch) -> None:
    import skycheck.cycle as cycle_mod

    class Exploding:
        @staticmethod
        def model_validate(*args: Any, **kwargs: Any) -> Any:
            raise ValueError("contract says no")

    monkeypatch.setattr(cycle_mod, "SegmentStatus", Exploding)
    for st in cycle(FakeSource()).statuses:
        assert st.color == "red" and st.hits[0].rule_id == "NO_DATA"
        assert "ValueError" in st.hits[0].message


def test_segment_pipeline_exception_is_red_no_data(monkeypatch: pytest.MonkeyPatch) -> None:
    import skycheck.cycle as cycle_mod

    real = cycle_mod.evaluate_segment

    def boom(segment: Any, *args: Any, **kwargs: Any) -> Any:
        if segment.segment_id == "LAL-TPA":
            raise RuntimeError("boom")
        return real(segment, *args, **kwargs)

    monkeypatch.setattr(cycle_mod, "evaluate_segment", boom)
    res = cycle(FakeSource())
    st = _status(res, "LAL-TPA")
    assert (st.color, st.weather_color, st.traffic_color) == ("red", "red", "red")
    assert [h.rule_id for h in st.hits] == ["NO_DATA", "NO_PREDICTION"]
    assert "RuntimeError" in st.hits[0].message
    assert sorted(st.missing_stations) == ["KLAL", "KTPA"] and st.p_below_limits is None
    assert _status(res, "ISM-MCO").hits != st.hits  # other segments still evaluated


def test_freshness_exception_reds_every_segment(monkeypatch: pytest.MonkeyPatch) -> None:
    import skycheck.cycle as cycle_mod

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise ValueError("freshness broke")

    monkeypatch.setattr(cycle_mod, "segment_freshness", broken)
    for st in cycle(FakeSource()).statuses:
        assert st.color == "red" and st.hits[0].rule_id == "NO_DATA"


def test_statuses_are_deterministic() -> None:
    a = cycle(FakeSource()).model_dump_json()
    b = cycle(FakeSource()).model_dump_json()
    assert a == b


class _AdvancingClock:
    """A live-like clock that moves forward each time it is read."""

    def __init__(self, start: datetime, step_s: float) -> None:
        self.t = start
        self.step = timedelta(seconds=step_s)

    def now(self) -> datetime:
        t = self.t
        self.t += self.step
        return t


class _SlowLiveSource(FakeSource):
    """Each fetch is stamped with the (advancing) clock, like LiveSource."""

    def __init__(self, clock: _AdvancingClock) -> None:
        super().__init__()
        self.clock = clock

    def fetch(self, feed: FeedName, at: datetime) -> FeedResult:
        res = super().fetch(feed, at)
        return FeedResult(feed, ok=res.ok, fetched_at=self.clock.now(), records=res.records)


def test_live_fetches_after_cycle_start_are_not_from_the_future() -> None:
    """Sequential fetches ~2 s apart: the last feeds land >5 s after `now` but are fresh."""
    clock = _AdvancingClock(NOW, 2.0)
    res = run_cycle(_SlowLiveSource(clock), clock, SEGMENTS, source_kind="live")  # type: ignore[arg-type]
    assert all(f.ok and not f.stale and f.age_s == 0 for f in res.feeds)
    assert all(f.last_success_at == res.valid_at for f in res.feeds)
    for st in res.statuses:
        assert not any("no valid last-success time" in h.message for h in st.hits)
        assert st.traffic_color == "yellow"


def test_fetch_time_beyond_the_fetch_window_is_still_future_and_stale() -> None:
    src = FakeSource()
    src.fetched_at = NOW + timedelta(minutes=10)  # fixed clock: window is empty
    res = cycle(src)
    assert all(f.stale for f in res.feeds)
    assert all(st.color == "red" for st in res.statuses)


# ---------------------------------------------------------------- ADR 0006: replay allowance


def test_replay_allows_the_recording_interval_on_traffic_only() -> None:
    """Replay limit = 360 s + 216 s = 576 s for traffic; live stays 360 s; weather unchanged."""
    for age, live_stale, replay_stale in (
        (361, True, False),
        (576, True, False),
        (577, True, True),
    ):
        src = FakeSource()
        src.fetched_at = NOW - timedelta(seconds=age)
        live = next(f for f in cycle(src).feeds if f.feed == "traffic")
        replay = next(f for f in cycle(src, source_kind="replay").feeds if f.feed == "traffic")
        assert (live.stale, replay.stale) == (live_stale, replay_stale), age
    src = FakeSource()
    src.fetched_at = NOW - timedelta(minutes=15, seconds=1)
    for kind in ("live", "replay"):  # weather feeds get no allowance
        assert next(f for f in cycle(src, source_kind=kind).feeds if f.feed == "metar").stale


def test_replay_stale_traffic_message_names_the_allowance() -> None:
    src = FakeSource()
    src.fetched_at = NOW - timedelta(seconds=600)
    res = cycle(src, source_kind="replay")
    for st in res.statuses:
        assert st.traffic_color == "red"
        msg = next(h.message for h in st.hits if "traffic feed is" in h.message)
        assert "replay recording allowance" in msg and "TEAM DEMO SETTING" in msg


def test_live_traffic_message_has_no_allowance() -> None:
    src = FakeSource()
    src.fetched_at = NOW - timedelta(seconds=400)
    msg = next(h.message for h in cycle(src).statuses[0].hits if "traffic feed is" in h.message)
    assert "limit 6 min" in msg and "allowance" not in msg


# ---------------------------------------------------------------- ADR 0006: who gets the allowance


class _LiveLike(LiveSource):
    """A LiveSource that serves the fake feeds (no network, no settings)."""

    def __init__(self, fake: FakeSource) -> None:  # noqa: D107 - skip LiveSource setup
        self._fake = fake

    def fetch(self, feed: FeedName, at: datetime) -> FeedResult:
        return self._fake.fetch(feed, at)


def test_source_kind_must_be_given() -> None:
    import inspect

    param = inspect.signature(run_cycle).parameters["source_kind"]
    assert param.default is inspect.Parameter.empty
    with pytest.raises(TypeError):
        run_cycle(FakeSource(), FixedClock(NOW), SEGMENTS)  # type: ignore[call-arg]


def test_a_live_source_labeled_replay_is_judged_live() -> None:
    fake = FakeSource()
    fake.fetched_at = NOW - timedelta(seconds=400)  # fresh under 576 s, stale under 360 s
    res = run_cycle(_LiveLike(fake), FixedClock(NOW), SEGMENTS, source_kind="replay")
    assert res.source == "live"
    traffic = next(f for f in res.feeds if f.feed == "traffic")
    assert traffic.stale and traffic.max_age_s == 360
    assert all(st.traffic_color == "red" for st in res.statuses)


@pytest.mark.parametrize(("kind", "traffic_limit"), [("live", 360), ("replay", 576)])
def test_feed_status_carries_the_effective_limit(kind: str, traffic_limit: int) -> None:
    res = cycle(FakeSource(), source_kind=kind)
    by = {f.feed: f for f in res.feeds}
    assert by["traffic"].max_age_s == traffic_limit
    assert by["metar"].max_age_s == 900 and by["metar"].limit_text == "15 min"
    assert ("allowance" in (by["traffic"].limit_text or "")) == (kind == "replay")


# ------------------------------------------------------------ thunderstorm within 20 mi
def cwa_polygon(lon: float, lat: float, half: float = 0.05, ref: str = "cwa:t") -> RawRecord:
    ring = [
        [lon - half, lat - half],
        [lon + half, lat - half],
        [lon + half, lat + half],
        [lon - half, lat + half],
        [lon - half, lat - half],
    ]
    body = {"type": "Feature", "geometry": {"type": "Polygon", "coordinates": [ring]}}
    return RawRecord("cwa", ref, NOW, json.dumps({**body, "properties": {}}))


def _ts_hit(st: Any) -> bool:
    return any(h.rule_id == "TS_WITHIN_20" and h.color == "red" for h in st.hits)


def test_committed_geometry_covers_every_segment_and_station() -> None:
    geo = load_geometry(DATA)
    assert {s.segment_id for s in SEGMENTS} <= set(geo.lines)
    assert set(STATIONS) <= set(geo.station_locations)


def test_cwa_over_tampa_reds_lal_tpa_but_not_the_east_coast() -> None:
    src = FakeSource()
    src.cwa_records = [cwa_polygon(-82.45, 27.97)]  # just east of KTPA, on the segment
    res = cycle(src)
    assert _ts_hit(_status(res, "LAL-TPA")) and _status(res, "LAL-TPA").color == "red"
    for seg in ("MCO-MLB", "MCO-TIX", "ISM-MCO"):
        assert not _ts_hit(_status(res, seg)), seg
        assert _status(res, seg).color == "yellow"


def test_metar_ts_at_a_non_assigned_station_reds_segments_within_20_mi() -> None:
    src = FakeSource()
    # KGIF is assigned to LAL-STX/ISM-STX only; LAL-TPA's line ends at Lakeland ~13 mi away
    src.metar_records = [metar(s, wxString="+TSRA") if s == "KGIF" else metar(s) for s in STATIONS]
    res = cycle(src)
    assert _ts_hit(_status(res, "LAL-TPA"))
    assert not _ts_hit(_status(res, "MCO-MLB"))


def test_unmeasurable_cwa_reds_every_segment() -> None:
    src = FakeSource()
    src.cwa_records = [RawRecord("cwa", "cwa:bad", NOW, "not json")]
    for st in cycle(src).statuses:
        assert st.color == "red"
        assert any(h.rule_id == "NO_DATA" and "cwa:bad" in h.message for h in st.hits)


def test_segment_without_a_line_is_red_no_data() -> None:
    res = run_cycle(
        FakeSource(), FixedClock(NOW), SEGMENTS, source_kind="live", geometry=CorridorGeometry()
    )
    for st in res.statuses:
        assert st.color == "red"
        assert any("segment geometry is unknown" in h.message for h in st.hits)


def test_failed_cwa_feed_is_both_feed_and_thunderstorm_no_data() -> None:
    src = FakeSource()
    src.failing["cwa"] = "HTTP 503"
    for st in cycle(src).statuses:
        assert any("CWA thunderstorm areas are unavailable" in h.message for h in st.hits)


def test_recorded_fixture_day_checks_thunderstorms() -> None:
    """The committed recording at 08:00Z: every feed answers, so the hazard check is
    complete and no segment carries an "incomplete thunderstorm check" NO_DATA."""
    from skycheck.ingest.sources import ReplaySource

    res = run_cycle(
        ReplaySource(DATA / "fixtures" / "recordings"),
        FixedClock(NOW),
        SEGMENTS,
        source_kind="replay",
        data_dir=DATA,
    )
    cwa = next(f for f in res.feeds if f.feed == "cwa")
    assert cwa.ok
    for st in res.statuses:
        assert not any("thunderstorm check incomplete" in h.message for h in st.hits)
        assert not any("proximity has not been checked" in h.message for h in st.hits)


def test_cycle_keeps_raw_evidence_for_station_metars_and_cwa() -> None:
    src = FakeSource()
    src.cwa_records = [cwa_polygon(-82.45, 27.97, ref="cwa:abc")]
    res = cycle(src)
    by_ref = {r.ref: r for r in res.raw_records}
    assert by_ref["cwa:abc"].feed == "cwa" and '"Polygon"' in by_ref["cwa:abc"].text
    for obs in res.stations:
        assert by_ref[obs.raw_ref].text == obs.raw_text and by_ref[obs.raw_ref].feed == "metar"


def test_failed_cwa_feed_has_no_cwa_evidence() -> None:
    src = FakeSource()
    src.failing["cwa"] = "down"
    assert all(r.feed == "metar" for r in cycle(src).raw_records)


def _cwa_raw(features: list[Any]) -> Any:
    from skycheck.ingest.raw import RawFetch

    body = json.dumps({"type": "FeatureCollection", "features": features})
    return RawFetch(feed="cwa", url="u", fetched_at=NOW, ok=True, payload=body)


def _cwa_status(features: list[Any]) -> Any:
    from skycheck.ingest.aviationweather import parse_cwa

    class _Src(FakeSource):
        def fetch(self, feed: FeedName, at: datetime) -> FeedResult:
            if feed == "cwa":
                return parse_cwa(_cwa_raw(features))
            return super().fetch(feed, at)

    return _status(cycle(_Src()), "LAL-TPA")


_FAR = json.loads(cwa_polygon(-80.6, 28.1).payload)


def test_cwa_with_null_properties_is_measured_end_to_end() -> None:
    over_lal_tpa = {**json.loads(cwa_polygon(-82.45, 27.97).payload), "properties": None}
    st = _cwa_status([over_lal_tpa, _FAR])
    assert st.color == "red" and _ts_hit(st)


@pytest.mark.parametrize("bad", ["text", 7, None, ["x"]])
def test_non_object_cwa_entry_fails_the_feed_end_to_end(bad: Any) -> None:
    st = _cwa_status([bad, _FAR])
    assert st.color == "red"
    assert any(h.rule_id == "NO_DATA" and "cwa feed failed" in h.message for h in st.hits)


def test_raw_evidence_failure_does_not_suppress_the_cycle(monkeypatch: pytest.MonkeyPatch) -> None:
    import skycheck.cycle as cycle_mod

    def boom(*_: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(cycle_mod, "raw_evidence", boom)
    res = cycle(FakeSource())
    assert res.raw_records == [] and len(res.statuses) == len(res.segments)


@pytest.mark.parametrize("cover", ["OVC", "BKN", "VV"])
def test_ceiling_layer_without_height_is_no_data(cover: str) -> None:
    """Pins the ingest/rules coupling: a BKN/OVC/VV with no base is a missing sky
    condition (NO_DATA), never "no ceiling"."""
    src = FakeSource()
    src.metar_records = [
        metar(s, clouds=[{"cover": cover}]) if s == "KTPA" else metar(s) for s in STATIONS
    ]
    st = _status(cycle(src), "LAL-TPA")
    assert st.color == "red" and st.missing_stations == ["KTPA"]
