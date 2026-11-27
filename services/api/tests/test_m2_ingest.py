"""M2 data lane: hazards, cycle wiring (colors from rules), fact integrity, re-aging, /raw."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from skycheck.api.main import create_app
from skycheck.clock import FixedClock
from skycheck.config import REPO_ROOT, Settings
from skycheck.contracts import CycleResult, FeedName, SegmentStatus
from skycheck.core import fact_ids
from skycheck.cycle import (
    WEATHER_FEEDS,
    load_segment_lines,
    load_station_coords,
    reage_result,
    run_cycle,
)
from skycheck.ingest import aviationweather
from skycheck.ingest.hazards import normalize_hazard, parse_hazards
from skycheck.ingest.raw import RawFetch
from skycheck.ingest.source import RawRecord
from skycheck.ingest.sources import ReplaySource
from skycheck.store.cycle_store import MemoryCycleStore
from tests.test_cycle import NOW, SEGMENTS, STATIONS, FakeSource, metar

DATA = REPO_ROOT / "data"
FIX = DATA / "fixtures" / "recordings"
AT = datetime(2026, 11, 26, 8, 0, tzinfo=UTC)
ALL_SEGMENTS = {s.segment_id for s in SEGMENTS}


# ------------------------------------------------------------------ hazards
def feature(hazard: str | None, geometry: dict[str, Any], **props: Any) -> dict[str, Any]:
    p = dict(props)
    if hazard is not None:
        p["hazard"] = hazard
    return {"type": "Feature", "properties": p, "geometry": geometry}


def poly(lon: float, lat: float, d: float = 0.3) -> dict[str, Any]:
    ring = [[lon - d, lat - d], [lon + d, lat - d], [lon + d, lat + d], [lon - d, lat + d]]
    return {"type": "Polygon", "coordinates": [[*ring, ring[0]]]}


def rec(feed: str, ref: str, f: dict[str, Any]) -> RawRecord:
    return RawRecord(feed, ref, AT, json.dumps(f))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("raw", "norm"),
    [
        ("TS", "ts"),
        ("ts", "ts"),
        ("CONVECTIVE", "ts"),
        ("Thunderstorm", "ts"),
        ("IFR", "ifr"),
        ("MT_OBSC", "ifr"),
        ("TURB-HI", "turb"),
        ("TURB-LO", "turb"),
        ("turbulence", "turb"),
        ("ICE", "ice"),
        ("icing", "ice"),
        ("LLWS", "llws"),
        ("SFC_WND", "sfc_wnd"),
    ],
)
def test_hazard_normalization(raw: str, norm: str) -> None:
    assert normalize_hazard(raw) == norm


def test_cwa_ts_area_near_corridor_in_force() -> None:
    cwa = feature(
        "TS",
        poly(-82.0, 28.0),
        validTimeFrom=int((AT - timedelta(hours=1)).timestamp()),
        validTimeTo=int((AT + timedelta(hours=1)).timestamp()),
    )
    parsed = parse_hazards([rec("cwa", "cwa:abc123", cwa)], AT)
    assert parsed.problems == []
    (area,) = parsed.areas
    assert (area.feed, area.hazard, area.id, area.raw_ref) == ("cwa", "ts", "abc123", "cwa:abc123")
    assert area.valid_from == AT - timedelta(hours=1) and area.valid_to == AT + timedelta(hours=1)
    assert area.geometry["coordinates"][0][0] == [-82.3, 27.7]  # (lon, lat)


def test_hazards_outside_time_or_corridor_are_dropped() -> None:
    far = feature("TS", poly(-100.0, 35.0), validTimeFrom=0, validTimeTo=4_000_000_000)
    expired = feature("TS", poly(-82.0, 28.0), validTimeFrom=0, validTimeTo=int(AT.timestamp()) - 1)
    future = feature(
        "TS", poly(-82.0, 28.0), validTimeFrom=int(AT.timestamp()) + 60, validTimeTo=4_000_000_000
    )
    parsed = parse_hazards(
        [rec("cwa", f"cwa:{i}", f) for i, f in enumerate([far, expired, future])], AT
    )
    assert parsed.areas == [] and parsed.problems == []


def test_cwa_without_hazard_or_times_is_cautious() -> None:
    parsed = parse_hazards([rec("cwa", "cwa:x1", feature(None, poly(-81.5, 28.5)))], AT)
    (area,) = parsed.areas
    assert area.hazard == "ts" and area.valid_from is None and area.valid_to is None


def test_gairmet_snapshot_window_is_half_open_three_hours() -> None:
    f = feature("IFR", poly(-81.5, 28.3), validTime="2026-11-26T09:00:00.000Z", tag="3E")
    r = rec("gairmet", "gairmet:IFR:d1", f)
    assert parse_hazards([r], datetime(2026, 11, 26, 8, 59, tzinfo=UTC)).areas == []
    (a,) = parse_hazards([r], datetime(2026, 11, 26, 9, 0, tzinfo=UTC)).areas
    assert (
        a.hazard == "ifr" and a.id == "IFR-d1" and a.valid_to == a.valid_from + timedelta(hours=3)
    )
    assert parse_hazards([r], datetime(2026, 11, 26, 11, 59, tzinfo=UTC)).areas
    assert parse_hazards([r], datetime(2026, 11, 26, 12, 0, tzinfo=UTC)).areas == []


def test_gairmet_freezing_level_lines_are_ignored_not_a_problem() -> None:
    line = {"type": "LineString", "coordinates": [[-82.0, 28.0], [-81.0, 28.0]]}
    f = feature("FZLVL", line, validTime="2026-11-26T08:00:00.000Z", level="120")
    parsed = parse_hazards([rec("gairmet", "gairmet:FZLVL:z", f)], AT)
    assert parsed.areas == [] and parsed.problems == []


@pytest.mark.parametrize(
    "bad",
    [
        feature("TS", {"type": "Point", "coordinates": [-82, 28]}),
        feature("TS", {"type": "Polygon", "coordinates": [[[-81.5, 28.3], [-81.4, 28.4]]]}),
        feature("TS", {"type": "Polygon", "coordinates": [[["a", "b"]] * 4]}),
        feature("TS", {}),
    ],
)
def test_unreadable_cwa_geometry_is_a_problem_never_silently_dropped(bad: dict[str, Any]) -> None:
    parsed = parse_hazards([rec("cwa", "cwa:bad", bad)], AT)
    assert parsed.areas == [] and len(parsed.problems) == 1


def test_malformed_record_far_outside_the_corridor_is_skipped_not_a_problem() -> None:
    far = feature("TS", {"type": "Polygon", "coordinates": [[[1, 2], [3, 4]]]})  # short ring
    parsed = parse_hazards([rec("cwa", "cwa:far", far)], AT)
    assert parsed.areas == [] and parsed.problems == []
    # unreadable coordinates cannot be placed, so they stay a problem (fail-safe)
    odd = feature("TS", {"type": "Polygon", "coordinates": [[["a", "b"]] * 4]})
    assert len(parse_hazards([rec("cwa", "cwa:odd", odd)], AT).problems) == 1


def test_cwa_window_is_half_open_like_the_rules() -> None:
    f = feature(
        "TS",
        poly(-81.5, 28.3),
        validTimeFrom="2026-11-26T08:00:00Z",
        validTimeTo="2026-11-26T09:00:00Z",
    )
    r = rec("cwa", "cwa:w", f)
    assert parse_hazards([r], datetime(2026, 11, 26, 8, 59, tzinfo=UTC)).areas
    assert parse_hazards([r], datetime(2026, 11, 26, 9, 0, tzinfo=UTC)).areas == []
    assert (
        len(parse_hazards([r], datetime(2026, 11, 26, 7, 0, tzinfo=UTC), any_time=True).areas) == 1
    )


def test_gairmet_without_hazard_or_time_is_a_problem() -> None:
    no_hazard = feature(None, poly(-82, 28), validTime="2026-11-26T08:00:00.000Z")
    no_time = feature("IFR", poly(-82, 28))
    parsed = parse_hazards(
        [rec("gairmet", "gairmet:a:1", no_hazard), rec("gairmet", "gairmet:b:2", no_time)], AT
    )
    assert len(parsed.problems) == 2


def test_recorded_gairmet_fixture_parses_without_problems() -> None:
    src = ReplaySource(FIX, data_dir=DATA)
    g = src.fetch("gairmet", AT)
    assert g.ok and len(g.records) == 59
    parsed = parse_hazards(g.records, datetime(2026, 11, 26, 9, 0, tzinfo=UTC))
    assert parsed.problems == []
    assert {a.hazard for a in parsed.areas} <= {"ifr", "turb", "ice", "llws", "sfc_wnd"}
    assert parsed.areas and all(a.raw_ref in {r.ref for r in g.records} for a in parsed.areas)
    # 08:00 is before the first snapshot that touches Florida: nothing in force
    assert parse_hazards(g.records, AT).areas == []


def test_recorded_taf_records_keep_raw_text() -> None:
    taf = ReplaySource(FIX, data_dir=DATA).fetch("taf", AT)
    assert taf.ok and taf.records
    r = next(x for x in taf.records if x.ref.startswith("taf:KISM:"))
    assert "TAF KISM" in json.loads(r.payload)["rawTAF"] and r.observed_at.tzinfo is not None


# ------------------------------------------------------------------ METAR parsing edges
def metar_fetch(entries: list[dict[str, Any]]) -> RawFetch:
    return RawFetch("metar", "u", AT, ok=True, payload=json.dumps(entries))


def test_malformed_and_stale_metar_entries() -> None:
    good = {"icaoId": "KLAL", "obsTime": int(AT.timestamp()), "visib": "M", "clouds": []}
    old = {"icaoId": "KTPA", "obsTime": int((AT - timedelta(hours=5)).timestamp()), "visib": 10}
    junk: list[Any] = [{"icaoId": "KMCO"}, {"obsTime": 1}, "text", 7, None, {"icaoId": "KISM"}]
    res = aviationweather.parse_metar(metar_fetch([good, old, *junk]))
    assert res.ok and {r.ref.split(":")[1] for r in res.records} == {"KLAL", "KTPA"}
    assert "KMCO" in res.missing_stations and "KLAL" not in res.missing_stations
    res = aviationweather.parse_metar(metar_fetch([{"icaoId": "KMCO"}, "x"]))
    assert not res.ok  # nothing parseable is a failure, not "no weather"


def test_m_visibility_and_m_sky_are_not_readings() -> None:
    src = FakeSource([])
    src.metar_records = [metar("KLAL", visib="M", clouds=[{"cover": "M", "base": None}])]
    res = run_cycle(src, FixedClock(NOW), SEGMENTS, data_dir=DATA)
    obs = next(s for s in res.stations if s.icao == "KLAL")
    assert obs.visibility_mi is None and obs.sky_reported is False and not obs.missing
    # CLR / SKC are a reported sky, not missing
    src.metar_records = [metar("KLAL", clouds=[{"cover": "SKC", "base": None}])]
    obs = next(s for s in run_cycle(src, FixedClock(NOW), SEGMENTS).stations if s.icao == "KLAL")
    assert obs.sky_reported and obs.ceiling_ft is None


# ------------------------------------------------------------------ corridor data
def test_stations_have_coordinates_and_segments_have_lines() -> None:
    coords = load_station_coords(DATA)
    assert set(aviationweather.STATIONS) <= set(coords)
    assert all(-83 < lon < -80 and 27 < lat < 29 for lat, lon in coords.values())
    lines = load_segment_lines(DATA)
    assert set(lines) == ALL_SEGMENTS and all(len(v) >= 2 for v in lines.values())


def test_aviationweather_stations_match_stations_json() -> None:
    doc = json.loads((DATA / "corridor" / "stations.json").read_text())
    assert set(aviationweather.STATIONS) == {
        s for seg in doc["segments"].values() for s in seg["stations"]
    }


# ------------------------------------------------------------------ cycle: colors from rules
def replay_cycle(
    disable: tuple[str, ...] = (), at: datetime = AT, previous: CycleResult | None = None
) -> CycleResult:
    src = ReplaySource(FIX, data_dir=DATA)
    for name in disable:
        src.disable(name)
    return run_cycle(src, FixedClock(at), data_dir=DATA, previous=previous)


def by_id(res: CycleResult) -> dict[str, SegmentStatus]:
    return {s.segment_id: s for s in res.statuses}


def has_no_data(s: SegmentStatus) -> bool:
    return any(h.rule_id == "NO_DATA" and h.color == "red" for h in s.hits)


def test_every_segment_gets_a_status_and_green_needs_a_prediction() -> None:
    res = replay_cycle()
    assert set(by_id(res)) == ALL_SEGMENTS == {s.segment_id for s in res.segments}
    assert all(s.color != "green" or s.p_below_limits is not None for s in res.statuses)
    # KTIX has no METAR in the fixture window: MCO-TIX has no prediction, so it is not green
    tix = by_id(res)["MCO-TIX"]
    assert tix.p_below_limits is None and tix.color != "green"
    assert any(h.rule_id == "NO_PREDICTION" for h in tix.hits)


@pytest.mark.parametrize("feed", WEATHER_FEEDS)
def test_unplugging_a_weather_feed_turns_every_segment_red(feed: FeedName) -> None:
    res = replay_cycle(disable=(feed,))
    assert not next(f for f in res.feeds if f.feed == feed).ok
    statuses = by_id(res)
    assert set(statuses) == ALL_SEGMENTS
    for s in statuses.values():
        assert s.color == "red" and s.weather_color == "red" and has_no_data(s), s.segment_id
        cited = {fid for h in s.hits for fid in h.fact_ids}
        assert fact_ids.freshness(feed, res.valid_at) in cited or s.missing_stations


def test_weather_feeds_are_exactly_the_color_inputs() -> None:
    # ADR 0006: a feed joins WEATHER_FEEDS the moment a color rule reads it.
    assert set(WEATHER_FEEDS) == {"metar", "pirep", "cwa"}


@pytest.mark.parametrize("feed", ["taf", "gairmet"])
def test_non_color_feed_outage_is_visible_but_not_no_data(feed: FeedName) -> None:
    base = by_id(replay_cycle())
    res = replay_cycle(disable=(feed,))
    status = next(f for f in res.feeds if f.feed == feed)
    assert not status.ok  # top bar shows the outage
    assert {k: v.color for k, v in by_id(res).items()} == {k: v.color for k, v in base.items()}


def test_unplugging_traffic_does_not_touch_weather_colors() -> None:
    base = by_id(replay_cycle())
    down = by_id(replay_cycle(disable=("traffic",)))
    assert {k: v.weather_color for k, v in base.items()} == {
        k: v.weather_color for k, v in down.items()
    }


def test_lakeland_stations_down_turn_the_three_lakeland_segments_red() -> None:
    res = replay_cycle(disable=("KLAL", "KGIF", "KBOW"))
    statuses = by_id(res)
    for seg in ("LAL-TPA", "LAL-STX", "ISM-STX"):
        s = statuses[seg]
        assert s.color == "red" and has_no_data(s)
        assert {"KLAL"} <= set(s.missing_stations)
    assert set(statuses["LAL-STX"].missing_stations) == {"KLAL", "KGIF", "KBOW"}
    assert not has_no_data(statuses["ISM-MCO"])  # untouched: ISM, MCO, ORL are all reporting
    assert statuses["LAL-STX"].borrowed_station


def test_one_stale_station_of_several_makes_the_segment_red() -> None:
    src = FakeSource()
    src.metar_records = [
        metar(s, NOW - timedelta(minutes=100 if s == "KGIF" else 10)) for s in STATIONS
    ]
    res = run_cycle(src, FixedClock(NOW), SEGMENTS, data_dir=DATA)
    statuses = by_id(res)
    assert statuses["LAL-STX"].color == "red" and has_no_data(statuses["LAL-STX"])
    assert statuses["ISM-STX"].color == "red"  # KGIF is assigned to it too
    assert not has_no_data(statuses["LAL-TPA"])  # KGIF is not


def test_station_exactly_at_the_limit_is_not_stale_and_just_past_it_is() -> None:
    for minutes, red in ((90, False), (91, True)):
        src = FakeSource()
        src.metar_records = [
            metar(s, NOW - timedelta(minutes=minutes if s == "KTPA" else 5)) for s in STATIONS
        ]
        st = by_id(run_cycle(src, FixedClock(NOW), SEGMENTS, data_dir=DATA))["LAL-TPA"]
        assert has_no_data(st) is red, minutes


def test_metar_answer_with_only_foreign_stations_is_all_red() -> None:
    res = run_cycle(FakeSource(["KJFK", "KSFO"]), FixedClock(NOW), SEGMENTS, data_dir=DATA)
    assert all(s.missing for s in res.stations)
    assert all(s.color == "red" and has_no_data(s) for s in res.statuses)


def test_unreadable_hazard_record_fails_its_feed_and_every_segment() -> None:
    class Source(FakeSource):
        def fetch(self, feed: FeedName, at: datetime) -> Any:
            res = super().fetch(feed, at)
            if feed == "cwa":
                bad = RawRecord("cwa", "cwa:bad", at, json.dumps(feature("TS", {})))
                return type(res)(feed, ok=True, fetched_at=at, records=[bad])
            return res

    res = run_cycle(Source(), FixedClock(NOW), SEGMENTS, data_dir=DATA)
    cwa = next(f for f in res.feeds if f.feed == "cwa")
    assert not cwa.ok and "unreadable" in (cwa.error or "")
    assert all(s.color == "red" and has_no_data(s) for s in res.statuses)


def test_hazards_land_in_the_result_with_facts_and_raw() -> None:
    class Source(FakeSource):
        def fetch(self, feed: FeedName, at: datetime) -> Any:
            res = super().fetch(feed, at)
            if feed == "cwa":
                f = feature("TS", poly(-82.0, 28.0), validTimeTo=int(at.timestamp()) + 3600)
                r = RawRecord("cwa", "cwa:storm1", at, json.dumps(f))
                return type(res)(feed, ok=True, fetched_at=at, records=[r])
            return res

    res = run_cycle(Source(), FixedClock(NOW), SEGMENTS, data_dir=DATA)
    (area,) = res.hazards
    fact = next(f for f in res.facts if f.id == fact_ids.hazard("cwa", area.id))
    assert fact.kind == "cwa" and fact.raw_ref == "cwa:storm1" and fact.sim is False
    assert any(r.ref == "cwa:storm1" and "storm" not in r.payload for r in res.raw)


# ------------------------------------------------------------------ never green by accident
def test_rules_module_missing_means_red_everywhere(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "skycheck.core.rules", None)  # import raises
    res = run_cycle(FakeSource(), FixedClock(NOW), SEGMENTS, data_dir=DATA)
    assert {s.segment_id for s in res.statuses} == ALL_SEGMENTS
    assert all(s.color == "red" and has_no_data(s) for s in res.statuses)
    assert_fact_integrity(res)


def test_a_segment_whose_evaluation_raises_is_red_and_the_rest_survive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import skycheck.core.rules as rules

    real = rules.evaluate_segment

    def flaky(inp: Any) -> Any:
        if inp.segment_id == "MCO-MLB":
            raise ZeroDivisionError("boom")
        return real(inp)

    monkeypatch.setattr(rules, "evaluate_segment", flaky)
    res = run_cycle(FakeSource(), FixedClock(NOW), SEGMENTS, data_dir=DATA)
    statuses = by_id(res)
    assert statuses["MCO-MLB"].color == "red" and has_no_data(statuses["MCO-MLB"])
    assert statuses["LAL-TPA"].color != "red"
    assert_fact_integrity(res)


def test_a_hit_citing_a_missing_fact_is_forced_red(monkeypatch: pytest.MonkeyPatch) -> None:
    import skycheck.core.rules as rules

    real = rules.evaluate_segment

    def dangling(inp: Any) -> Any:
        st: SegmentStatus = real(inp)
        if inp.segment_id != "LAL-TPA":
            return st
        hit = st.hits[0].model_copy(update={"fact_ids": ["F-NOPE-1"]})
        return st.model_copy(update={"hits": [hit, *st.hits[1:]]})

    monkeypatch.setattr(rules, "evaluate_segment", dangling)
    res = run_cycle(FakeSource(), FixedClock(NOW), SEGMENTS, data_dir=DATA)
    st = by_id(res)["LAL-TPA"]
    assert st.color == "red" and has_no_data(st)
    assert_fact_integrity(res)


# ------------------------------------------------------------------ fact integrity
def assert_fact_integrity(res: CycleResult) -> None:
    ids = [f.id for f in res.facts]
    assert len(ids) == len(set(ids)), "duplicate fact ids"
    known = set(ids)
    for s in res.statuses:
        for h in s.hits:
            assert set(h.fact_ids) <= known, (s.segment_id, h.rule_id, set(h.fact_ids) - known)
    raw = {r.ref for r in res.raw}
    for f in res.facts:
        if f.raw_ref is not None:
            assert f.raw_ref in raw, f.id
        assert f.sim is False


@pytest.mark.parametrize(
    "disable",
    [
        (),
        ("metar",),
        ("cwa",),
        ("gairmet",),
        ("taf",),
        ("pirep",),
        ("KLAL", "KGIF", "KBOW"),
        ("KMCO",),
    ],
)
def test_every_fact_id_in_every_hit_exists(disable: tuple[str, ...]) -> None:
    res = replay_cycle(disable=disable)
    assert_fact_integrity(res)
    assert res.facts  # something is always there to cite


def test_metar_fact_text_values_source_and_raw() -> None:
    src = FakeSource()
    src.metar_records = [
        metar(
            s,
            NOW - timedelta(minutes=3),
            visib="2",
            clouds=[{"cover": "BKN", "base": 800}],
            wxString="+TSRA",
        )
        for s in STATIONS
    ]
    res = run_cycle(src, FixedClock(NOW), SEGMENTS, data_dir=DATA)
    t = NOW - timedelta(minutes=3)
    fact = next(f for f in res.facts if f.id == fact_ids.metar("KLAL", t))
    assert fact.kind == "metar"
    assert fact.text == "KLAL visibility 2 mi, ceiling 800 ft, +TSRA at 07:57Z"
    assert fact.values == {"visibility_mi": 2.0, "ceiling_ft": 800}
    assert fact.source == "METAR KLAL 260757Z" and fact.raw_ref == "metar:KLAL:202611260757Z"
    raw = next(r for r in res.raw if r.ref == fact.raw_ref)
    assert json.loads(raw.payload)["icaoId"] == "KLAL" and raw.feed == "metar" and not raw.sim


def test_facts_are_deterministic_for_a_replayed_cycle() -> None:
    a, b = replay_cycle(), replay_cycle()
    assert [f.model_dump() for f in a.facts] == [f.model_dump() for f in b.facts]
    assert [r.model_dump() for r in a.raw] == [r.model_dump() for r in b.raw]


def test_freshness_fact_for_a_disabled_station_says_why() -> None:
    res = replay_cycle(disable=("KLAL",))
    fact = next(f for f in res.facts if f.id == fact_ids.freshness("KLAL", res.valid_at))
    assert fact.kind == "freshness" and "no usable METAR" in fact.text


# ------------------------------------------------------------------ API: re-aging and /raw
def make_api(result: CycleResult | None, wall: datetime) -> TestClient:
    store = MemoryCycleStore()
    if result is not None:
        store.put(result)
    return TestClient(create_app(Settings(skycheck_role="api"), FixedClock(wall), store))


def test_corridor_is_served_as_is_while_the_worker_is_alive() -> None:
    res = replay_cycle().model_copy(update={"written_at": NOW})
    body = make_api(res, NOW + timedelta(minutes=15)).get("/api/corridor").json()
    assert CycleResult.model_validate(body).statuses == res.statuses


@pytest.mark.parametrize("late", [timedelta(minutes=15, seconds=1), timedelta(hours=3)])
def test_corridor_goes_red_when_the_worker_result_is_too_old(late: timedelta) -> None:
    res = replay_cycle().model_copy(update={"written_at": NOW})
    r = make_api(res, NOW + late).get("/api/corridor")
    assert r.status_code == 200
    body = CycleResult.model_validate(r.json())
    assert {s.segment_id for s in body.statuses} == ALL_SEGMENTS
    for s in body.statuses:
        assert s.color == "red" and s.weather_color == "red" and has_no_data(s)
        assert set(s.missing_stations) == set(s.stations)
        msg = next(h.message for h in s.hits if h.rule_id == "NO_DATA")
        assert "worker result is" in msg and "min old" in msg
    assert_fact_integrity(body)


def test_corridor_reader_clock_behind_the_writer_is_red() -> None:
    res = replay_cycle().model_copy(update={"written_at": NOW})
    body = make_api(res, NOW - timedelta(seconds=60)).get("/api/corridor").json()
    assert all(s["color"] == "red" for s in body["statuses"])


def test_segment_without_a_status_is_served_red_no_data() -> None:
    res = replay_cycle().model_copy(update={"written_at": NOW})
    res = res.model_copy(
        update={"statuses": [s for s in res.statuses if s.segment_id != "LAL-TPA"]}
    )
    body = CycleResult.model_validate(make_api(res, NOW).get("/api/corridor").json())
    statuses = by_id(body)
    assert set(statuses) == ALL_SEGMENTS
    assert statuses["LAL-TPA"].color == "red" and has_no_data(statuses["LAL-TPA"])
    assert statuses["LAL-STX"] == by_id(res)["LAL-STX"]  # the others are untouched
    assert_fact_integrity(body)


def test_reage_result_is_pure() -> None:
    res = replay_cycle().model_copy(update={"written_at": NOW})
    assert reage_result(res, NOW) is res
    assert reage_result(res, NOW + timedelta(hours=1)) is not res


def test_raw_endpoint_returns_the_original_record() -> None:
    res = replay_cycle().model_copy(update={"written_at": NOW})
    client = make_api(res, NOW)
    ref = next(f.raw_ref for f in res.facts if f.kind == "metar")
    assert ref is not None
    r = client.get(f"/api/raw/{ref}")
    assert r.status_code == 200
    body = r.json()
    assert body["ref"] == ref and body["feed"] == "metar" and body["sim"] is False
    assert json.loads(body["payload"])["icaoId"] == ref.split(":")[1]


def test_raw_endpoint_unknown_ref_is_404_and_no_cycle_is_503() -> None:
    res = replay_cycle().model_copy(update={"written_at": NOW})
    assert make_api(res, NOW).get("/api/raw/metar:KXXX:200001010000Z").status_code == 404
    assert make_api(None, NOW).get("/api/raw/metar:KLAL:1").status_code == 503


def test_every_raw_ref_of_a_fact_is_fetchable() -> None:
    res = replay_cycle(disable=("KMCO",)).model_copy(update={"written_at": NOW})
    client = make_api(res, NOW)
    refs = [f.raw_ref for f in res.facts if f.raw_ref]
    assert refs
    for ref in refs:
        assert client.get(f"/api/raw/{ref}").status_code == 200
