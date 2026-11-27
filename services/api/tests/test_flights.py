"""Flights: colors at each flight's own ETAs, state, re-aging, and the /api/flights routes."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as hs

from skycheck.clock import FixedClock
from skycheck.config import REPO_ROOT
from skycheck.contracts import CycleResult, FlightDetail, HazardArea, RuleHit, SegmentInfo
from skycheck.core import rules
from skycheck.cycle import EtaContext, load_segments, reage_result, run_cycle
from skycheck.cycle import status_at_eta as _status_at_eta
from skycheck.ingest.hazards import in_force
from skycheck.sim.schedule import build_schedule, load_corridor
from skycheck.store.cycle_store import MemoryCycleStore
from tests.core.conftest import COORDS, LINE, T0, inputs, obs, square
from tests.test_api_routes import NOW, api, worker
from tests.test_cycle import FakeSource

INFO = SegmentInfo(segment_id="LAL-TPA", stations=["KLAL", "KTPA"])


def cwa(valid_from: datetime | None, valid_to: datetime | None) -> HazardArea:
    return HazardArea(
        id="ZJX-7",
        feed="cwa",
        hazard="ts",
        geometry=square(27.98, -82.2, 0.1),  # sits on the LAL-TPA line
        valid_from=valid_from,
        valid_to=valid_to,
    )


def status_at_eta(
    info: SegmentInfo, enter: datetime, c: EtaContext, stay: timedelta = timedelta(minutes=5)
) -> Any:
    return _status_at_eta(info, enter, enter + stay, c)


def ctx(
    hazards: list[HazardArea] | None = None,
    *,
    age_min: float = 10,
    failed: frozenset[str] = frozenset(),
    traffic: tuple[RuleHit, ...] = (),
) -> EtaContext:
    areas = hazards or []
    return EtaContext(
        now=T0,
        obs_by_icao={
            "KLAL": obs("KLAL", age_min=age_min),
            "KTPA": obs("KTPA", age_min=age_min),
        },
        coords=dict(COORDS),
        lines={"LAL-TPA": list(LINE)},
        failed_feeds=failed,
        hazards_at=lambda t: [h for h in areas if in_force(h, t)],
        hazard_starts=lambda lo, hi: sorted(
            {h.valid_from for h in areas if h.valid_from and lo < h.valid_from <= hi}
        ),
        traffic_hits=traffic,
    )


def rule_ids(color_status: Any) -> set[str]:
    return {h.rule_id for h in color_status.hits}


# ------------------------------------------------------------ colors at the flight's ETAs
def test_no_hazard_no_prediction_is_yellow_at_any_eta() -> None:
    st = status_at_eta(INFO, T0 + timedelta(minutes=45), ctx())
    assert st.color == "yellow" and rule_ids(st) == {"NO_PREDICTION"}  # never green without p
    assert st.valid_at == T0 + timedelta(minutes=45)


def test_red_now_and_the_cwa_expires_before_the_eta_is_still_red() -> None:
    """CWA valid until T0+10: a product's expiry is not the storm's end (ADR 0005), so the
    flight arriving at T0+60 is still red."""
    area = cwa(None, T0 + timedelta(minutes=10))
    now_status = status_at_eta(INFO, T0, ctx([area]))
    assert now_status.color == "red" and "TS_WITHIN_20" in rule_ids(now_status)
    later = status_at_eta(INFO, T0 + timedelta(minutes=60), ctx([area]))
    assert later.color == "red" and "TS_WITHIN_20" in rule_ids(later)


def test_hazard_starting_before_the_eta_is_red_at_the_eta() -> None:
    """CWA valid from T0+30: not in force now, but the flight arrives at T0+60 inside it."""
    area = cwa(T0 + timedelta(minutes=30), T0 + timedelta(minutes=120))
    assert status_at_eta(INFO, T0, ctx([area])).color == "yellow"  # not yet in force
    early = status_at_eta(INFO, T0 + timedelta(minutes=10), ctx([area]))
    assert early.color == "yellow"
    at_eta = status_at_eta(INFO, T0 + timedelta(minutes=60), ctx([area]))
    assert at_eta.color == "red" and at_eta.weather_color == "red"
    hit = next(h for h in at_eta.hits if h.rule_id == "TS_WITHIN_20")
    assert hit.fact_ids == ["F-CWA-ZJX-7"]


def test_hazard_that_starts_while_the_flight_is_in_the_segment_counts() -> None:
    """Enter at T0+10, leave at T0+40; the CWA begins at T0+25: the flight meets it."""
    area = cwa(T0 + timedelta(minutes=25), T0 + timedelta(minutes=90))
    inside = status_at_eta(INFO, T0 + timedelta(minutes=10), ctx([area]), timedelta(minutes=30))
    assert inside.color == "red" and "TS_WITHIN_20" in rule_ids(inside)
    assert inside.valid_at == T0 + timedelta(minutes=10)
    before = status_at_eta(INFO, T0 + timedelta(minutes=10), ctx([area]), timedelta(minutes=10))
    assert before.color == "yellow"  # out of the segment before the area starts
    after = status_at_eta(INFO, T0 + timedelta(minutes=95), ctx([area]), timedelta(minutes=10))
    assert after.color == "red"  # it started before the exit; its expiry does not clear it


def test_traffic_down_is_red_no_data_at_every_eta() -> None:
    hit = RuleHit(
        rule_id="NO_DATA",
        color="red",
        message="traffic feed down",
        threshold_source="TEAM DEMO SETTING",
        fact_ids=["F-FRESH-TRAFFIC-202606181800"],
    )
    st = status_at_eta(INFO, T0 + timedelta(minutes=20), ctx(traffic=(hit,)))
    assert st.color == "red" and st.traffic_color == "red" and st.weather_color == "yellow"


def test_fresh_data_stays_fresh_for_a_future_eta() -> None:
    """A 80-min-old METAR is fresh now. An ETA 2 h out must not make it stale (limit 90 min)."""
    st = status_at_eta(INFO, T0 + timedelta(hours=2), ctx(age_min=80))
    assert "NO_DATA" not in rule_ids(st) and st.color == "yellow"


def test_stale_data_stays_stale_for_any_eta() -> None:
    for eta in (T0 - timedelta(minutes=30), T0, T0 + timedelta(hours=1)):
        st = status_at_eta(INFO, eta, ctx(age_min=100))
        assert st.color == "red" and "NO_DATA" in rule_ids(st)
        assert set(st.missing_stations) == {"KLAL", "KTPA"}


def test_failed_feed_is_red_at_every_eta() -> None:
    st = status_at_eta(INFO, T0 + timedelta(minutes=20), ctx(failed=frozenset({"cwa"})))
    assert st.color == "red" and "NO_DATA" in rule_ids(st)


def test_a_segment_already_entered_is_judged_by_todays_hazards() -> None:
    """ETA in the past (flight airborne): hazards in force NOW count, not those of the past."""
    area = cwa(T0 - timedelta(hours=3), T0 + timedelta(hours=1))
    assert status_at_eta(INFO, T0 - timedelta(hours=2), ctx([area])).color == "red"


# ------------------------------------------------------------ whole cycle
@pytest.fixture(scope="module")
def result() -> CycleResult:
    from skycheck.cycle import assigned_stations

    segments = load_segments(REPO_ROOT / "data")
    src = FakeSource(assigned_stations(segments))
    return run_cycle(src, FixedClock(NOW), segments, data_dir=REPO_ROOT / "data")


def test_cycle_builds_flights_with_statuses_at_their_etas(result: CycleResult) -> None:
    assert len(result.flights) == 32
    for d in result.flights:
        f = d.flight
        assert f.sim is True and f.id.startswith("SIM-1")
        assert [s.segment_id for s in d.statuses_at_eta] == [t.segment_id for t in f.timings]
        assert [s.valid_at for s in d.statuses_at_eta] == [t.enter_at for t in f.timings]
        assert f.status != "green"  # no model until M5: at best yellow
    ids = {f.id for f in result.facts}
    for d in result.flights:
        for s in d.statuses_at_eta:
            assert {fid for h in s.hits for fid in h.fact_ids} <= ids  # evidence exists


def test_flight_state_follows_the_cycle_time() -> None:
    from skycheck.cycle import flight_state

    flights = build_schedule("2026-11-26", load_corridor(REPO_ROOT / "data"))
    f = flights[0]
    last = f.timings[-1].exit_at
    assert flight_state(f, f.departure_at - timedelta(seconds=1)) == "scheduled"
    assert flight_state(f, f.departure_at) == "airborne"
    assert flight_state(f, last) == "airborne"
    assert flight_state(f, last + timedelta(seconds=1)) == "landed"


def test_exception_building_a_flight_is_red_no_data_never_green() -> None:
    from skycheck.cycle import _flight_details

    planned = build_schedule("2026-11-26", load_corridor(REPO_ROOT / "data"))[:2]
    bad = ctx()  # only knows LAL-TPA geometry: every other segment raises KeyError
    details = _flight_details(planned, load_segments(REPO_ROOT / "data"), bad)
    assert len(details) == 2
    for d in details:
        assert d.flight.status == "red"
        assert all(s.color == "red" and "NO_DATA" in rule_ids(s) for s in d.statuses_at_eta)


def test_flight_detail_contract_rejects_a_green_lie(result: CycleResult) -> None:
    d = result.flights[0]
    with pytest.raises(ValueError):
        FlightDetail(
            flight=d.flight.model_copy(update={"status": "green"}),
            statuses_at_eta=d.statuses_at_eta,
        )


# ------------------------------------------------------------ re-aging
def test_stale_worker_result_turns_every_flight_red(result: CycleResult) -> None:
    fresh = reage_result(result, result.written_at + timedelta(minutes=1))
    assert fresh.flights == result.flights
    stale = reage_result(result, result.written_at + timedelta(hours=1))
    assert len(stale.flights) == len(result.flights)
    ids = {f.id for f in stale.facts}
    for old, d in zip(result.flights, stale.flights, strict=True):
        assert d.flight.status == "red" and d.flight.state == old.flight.state
        assert [s.valid_at for s in d.statuses_at_eta] == [t.enter_at for t in d.flight.timings]
        for s in d.statuses_at_eta:
            assert s.color == "red" and "NO_DATA" in rule_ids(s)
            assert {fid for h in s.hits for fid in h.fact_ids} <= ids


def test_flight_with_unknown_segment_is_red_even_when_fresh(result: CycleResult) -> None:
    trimmed = result.model_copy(
        update={"segments": [i for i in result.segments if i.segment_id != "LAL-TPA"]}
    )
    out = reage_result(trimmed, trimmed.written_at)
    assert all(d.flight.status == "red" for d in out.flights)


# ------------------------------------------------------------ station ages and traffic
def test_station_metar_aging_since_the_cycle_turns_its_segments_and_flights_red() -> None:
    from skycheck.cycle import assigned_stations

    segments = load_segments(REPO_ROOT / "data")
    res = run_cycle(
        FakeSource(assigned_stations(segments)),
        FixedClock(NOW),
        segments,
        data_dir=REPO_ROOT / "data",
    )
    assert all(not o.missing and (o.age_s or 0) < 5400 for o in res.stations)
    aged_one = res.model_copy(
        update={
            "stations": [
                o.model_copy(update={"age_s": 80 * 60.0}) if o.icao == "KTPA" else o
                for o in res.stations
            ]
        }
    )
    # 5 min later on the wall clock: KTPA's METAR (80 min at the cycle) is 85, still fresh
    still = reage_result(aged_one, res.written_at + timedelta(minutes=5))
    assert not any(
        h.rule_id == "NO_DATA" and "KTPA" in h.message for s in still.statuses for h in s.hits
    )
    # 12 min later: 92 min > 90. Segments with KTPA are red NO_DATA.
    late = reage_result(aged_one, res.written_at + timedelta(minutes=12))
    by = {s.segment_id: s for s in late.statuses}
    ktpa = {i.segment_id for i in segments if "KTPA" in i.stations}
    assert ktpa
    for seg in ktpa:
        assert by[seg].color == "red" and by[seg].missing_stations == ["KTPA"]
    ids = {f.id for f in late.facts}
    touching = 0
    for d in late.flights:
        hit = False
        for t, st in zip(d.flight.timings, d.statuses_at_eta, strict=True):
            if t.segment_id in ktpa:
                hit = True
                assert st.color == "red" and st.valid_at == t.enter_at
                assert st.missing_stations == ["KTPA"]
                assert {fid for h in st.hits for fid in h.fact_ids} <= ids
        touching += hit
        if hit:
            assert d.flight.status == "red"
    assert touching > 0
    served = next(o for o in late.stations if o.icao == "KTPA")
    assert served.age_s == 80 * 60 + 12 * 60


def test_traffic_feed_down_makes_every_segment_and_flight_red() -> None:
    from skycheck.cycle import assigned_stations

    segments = load_segments(REPO_ROOT / "data")
    src = FakeSource(assigned_stations(segments))
    src.failing["traffic"] = "opensky 503"
    res = run_cycle(src, FixedClock(NOW), segments, data_dir=REPO_ROOT / "data")
    ids = {f.id for f in res.facts}
    for st in res.statuses:
        assert st.color == "red" and st.traffic_color == "red"
        hit = next(h for h in st.hits if h.message == "traffic feed down")
        assert hit.rule_id == "NO_DATA" and set(hit.fact_ids) <= ids
        assert hit.threshold_source == "TEAM DEMO SETTING"
    assert res.flights and all(d.flight.status == "red" for d in res.flights)
    ok = run_cycle(FakeSource(assigned_stations(segments)), FixedClock(NOW), segments)
    assert all(s.traffic_color == "green" for s in ok.statuses)


def test_traffic_older_than_the_limit_is_red_too() -> None:
    from skycheck.cycle import assigned_stations

    segments = load_segments(REPO_ROOT / "data")
    src = FakeSource(assigned_stations(segments))
    src.fetched_at = NOW - timedelta(minutes=10)  # 600 s > TRAFFIC_MAX_AGE 360 s
    res = run_cycle(src, FixedClock(NOW), segments)
    assert all(s.traffic_color == "red" for s in res.statuses)


# ------------------------------------------------------------ routes
def test_flights_routes(result: CycleResult) -> None:
    store = MemoryCycleStore()
    store.put(result)
    client = api(store)
    r = client.get("/api/flights")
    assert r.status_code == 200
    body = [FlightDetail.model_validate(x) for x in r.json()]
    assert len(body) == 32
    deps = [d.flight.departure_at for d in body]
    assert deps == sorted(deps)
    assert all(d.flight.sim for d in body)
    one = client.get(f"/api/flights/{body[3].flight.id}")
    assert one.status_code == 200 and one.json()["flight"]["id"] == body[3].flight.id
    assert client.get("/api/flights/SIM-999").status_code == 404
    assert client.get("/api/flights/..%2Fsecret").status_code == 404


def test_flights_503_before_first_cycle() -> None:
    assert api(MemoryCycleStore()).get("/api/flights").status_code == 503


def test_flights_are_reaged_by_the_api_clock(result: CycleResult) -> None:
    store = MemoryCycleStore()
    store.put(result)
    late = FixedClock(result.written_at + timedelta(hours=2))
    body = api(store, late).get("/api/flights").json()
    assert body and all(d["flight"]["status"] == "red" for d in body)
    one = api(store, late).get(f"/api/flights/{body[0]['flight']['id']}").json()
    assert one["flight"]["status"] == "red"


def test_worker_cycle_then_api_serves_flights() -> None:
    wc, store = worker()
    assert wc.post("/internal/cycle").status_code == 200
    r = api(store).get("/api/flights")
    assert r.status_code == 200 and len(r.json()) == 32
    assert wc.get("/api/flights").status_code == 404  # worker role does not mount public routes


# ------------------------------------------------------------ the ETA can only raise the color
_SEVERITY = {"green": 0, "yellow": 1, "red": 2}


@settings(max_examples=150, deadline=None)
@given(
    areas=hs.lists(
        hs.tuples(
            hs.floats(-0.3, 0.3),  # lat offset from the line
            hs.one_of(hs.none(), hs.integers(-60, 240)),  # valid_from offset (min)
            hs.one_of(hs.none(), hs.integers(-60, 240)),  # valid_to offset (min)
        ),
        max_size=4,
    ),
    enter=hs.integers(0, 180),
    stay=hs.integers(0, 60),
)
def test_eta_color_is_never_below_the_color_now(
    areas: list[tuple[float, int | None, int | None]], enter: int, stay: int
) -> None:
    """Rule 3: status_at_eta(...) >= evaluate_segment(now, hazards in force now)."""
    hazards = [
        HazardArea(
            id=f"Z-{i}",
            feed="cwa",
            hazard="ts",
            geometry=square(27.98 + dlat, -82.2, 0.1),
            valid_from=None if vf is None else T0 + timedelta(minutes=vf),
            valid_to=None if vt is None else T0 + timedelta(minutes=vt),
        )
        for i, (dlat, vf, vt) in enumerate(areas)
    ]
    c = ctx(hazards)
    eta = _status_at_eta(
        INFO, T0 + timedelta(minutes=enter), T0 + timedelta(minutes=enter + stay), c
    )
    now_status = rules.evaluate_segment(
        inputs(p_below_limits=None, hazards=[h for h in hazards if in_force(h, T0)])
    )
    assert _SEVERITY[eta.color] >= _SEVERITY[now_status.color]
