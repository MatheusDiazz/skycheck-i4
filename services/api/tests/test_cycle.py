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
from skycheck.cycle import assigned_stations, load_segments, run_cycle
from skycheck.ingest import aviationweather
from skycheck.ingest.obs import parse_visibility_mi
from skycheck.ingest.source import FeedResult, RawRecord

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
        elif feed in ("cwa", "gairmet"):
            recs = []  # nothing issued (hazard records must be valid GeoJSON features)
        else:
            recs = [RawRecord(feed, f"{feed}:x", at, "{}")]
        return FeedResult(feed, ok=True, fetched_at=self.fetched_at or at, records=recs)

    def disable(self, name: str) -> None: ...

    def enable(self, name: str) -> None: ...


def cycle(src: FakeSource, now: datetime = NOW, previous: Any = None) -> Any:
    return run_cycle(src, FixedClock(now), SEGMENTS, previous)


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
