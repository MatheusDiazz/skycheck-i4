"""Flights: colors at each flight's own ETAs, state, re-aging, and the /api/flights routes."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest

from skycheck.clock import FixedClock
from skycheck.config import REPO_ROOT
from skycheck.contracts import CycleResult, FlightDetail, HazardArea, SegmentInfo
from skycheck.cycle import EtaContext, load_segments, reage_result, run_cycle, status_at_eta
from skycheck.ingest.hazards import in_force
from skycheck.sim.schedule import build_schedule, load_corridor
from skycheck.store.cycle_store import MemoryCycleStore
from tests.core.conftest import COORDS, LINE, T0, obs, square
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


def ctx(
    hazards: list[HazardArea] | None = None,
    *,
    age_min: float = 10,
    failed: frozenset[str] = frozenset(),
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
    )


def rule_ids(color_status: Any) -> set[str]:
    return {h.rule_id for h in color_status.hits}


# ------------------------------------------------------------ colors at the flight's ETAs
def test_no_hazard_no_prediction_is_yellow_at_any_eta() -> None:
    st = status_at_eta(INFO, T0 + timedelta(minutes=45), ctx())
    assert st.color == "yellow" and rule_ids(st) == {"NO_PREDICTION"}  # never green without p
    assert st.valid_at == T0 + timedelta(minutes=45)


def test_red_now_but_hazard_expires_before_the_eta() -> None:
    """CWA valid until T0+10: the flight arriving at T0+60 does not meet it."""
    area = cwa(None, T0 + timedelta(minutes=10))
    now_status = status_at_eta(INFO, T0, ctx([area]))
    assert now_status.color == "red" and "TS_WITHIN_20" in rule_ids(now_status)
    later = status_at_eta(INFO, T0 + timedelta(minutes=60), ctx([area]))
    assert later.color == "yellow" and "TS_WITHIN_20" not in rule_ids(later)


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
