"""SIM schedule determinism, the cycle's flights and the /api/flights contract (no network)."""

from __future__ import annotations

import json
import shutil
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from skycheck.api.main import create_app
from skycheck.clock import FixedClock
from skycheck.config import REPO_ROOT, Settings
from skycheck.contracts import CycleResult, Flight
from skycheck.core import thresholds as th
from skycheck.ingest.sources import ReplaySource
from skycheck.sim.schedule import (
    LOCAL_TZ,
    ROUTE_WEIGHTS,
    load_routes,
    local_day,
    schedule_day,
)
from skycheck.store.cycle_store import MemoryCycleStore

FIX = REPO_ROOT / "data" / "fixtures" / "recordings"
NOW = datetime(2026, 11, 26, 8, 0, tzinfo=UTC)
DAY = date(2026, 11, 26)


def test_schedule_is_deterministic_per_day_and_differs_across_days() -> None:
    assert schedule_day(DAY) == schedule_day(DAY)
    assert schedule_day(DAY) != schedule_day(date(2026, 11, 27))


def test_schedule_size_ids_ranges_and_order() -> None:
    items = schedule_day(DAY)
    assert len(items) == th.DEMO_FLIGHTS_PER_DAY.value
    assert [i.number for i in items] == list(range(101, 101 + len(items)))
    deps = [i.departure_at for i in items]
    assert deps == sorted(deps) and all(d.tzinfo is not None for d in deps)
    for i in items:
        assert 120 <= i.cruise_mph <= 200
        assert 1000 <= i.cruise_alt_ft <= 3000
        local = i.departure_at.astimezone(LOCAL_TZ)
        assert local.date() == DAY
        assert th.DEMO_FIRST_DEPARTURE_HOUR.value <= local.hour <= th.DEMO_LAST_DEPARTURE_HOUR.value
        assert i.route_id in ROUTE_WEIGHTS
    assert {i.route_id for i in items} == set(ROUTE_WEIGHTS)  # all 4 routes fly


def test_local_day_uses_new_york_not_utc() -> None:
    assert local_day(datetime(2026, 11, 27, 2, 0, tzinfo=UTC)) == date(2026, 11, 26)
    with pytest.raises(ValueError):
        local_day(datetime(2026, 11, 26, 2, 0))


def test_routes_cover_the_four_demo_routes() -> None:
    routes = load_routes(REPO_ROOT / "data")
    assert set(routes) >= set(ROUTE_WEIGHTS)
    assert [leg.segment_id for leg in routes["ORL-TPA"]] == [
        "ISM-MCO",
        "ISM-STX",
        "LAL-STX",
        "LAL-TPA",
    ]


def _replay_store(wall: datetime) -> MemoryCycleStore:
    mem = MemoryCycleStore()
    TestClient(
        create_app(
            Settings(skycheck_role="worker", skycheck_source="replay"),
            FixedClock(NOW),
            mem,
            ReplaySource(FIX),
            wall_clock=FixedClock(wall),
        )
    ).post("/internal/cycle")
    return mem


def _client(mem: MemoryCycleStore, at: datetime) -> TestClient:
    return TestClient(create_app(Settings(skycheck_role="api"), FixedClock(at), mem))


def test_cycle_produces_sim_flights_never_greener_than_their_segments() -> None:
    wall = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
    stored = _replay_store(wall).latest()
    assert stored is not None
    assert stored.flights_error is None
    assert len(stored.flights) == th.DEMO_FLIGHTS_PER_DAY.value
    colors = {s.segment_id: s.color for s in stored.statuses}
    rank = {"green": 0, "yellow": 1, "red": 2}
    for f in stored.flights:
        assert f.sim is True and f.id.startswith("SIM-1")
        assert f.timings, f.id
        worst_now = max(rank[colors[t.segment_id]] for t in f.timings)
        assert rank[f.status] >= worst_now  # no AI/ETA reasoning lowers the observed color
        assert f.status != "green"  # pre-M5 no prediction: at best yellow (NO_PREDICTION)


def test_api_flights_list_detail_and_404() -> None:
    wall = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
    client = _client(_replay_store(wall), wall + timedelta(seconds=30))
    r = client.get("/api/flights")
    assert r.status_code == 200
    flights = [Flight.model_validate(x) for x in r.json()]
    assert len(flights) == th.DEMO_FLIGHTS_PER_DAY.value
    assert all(f.sim for f in flights)
    assert [f.departure_at for f in flights] == sorted(f.departure_at for f in flights)
    one = client.get(f"/api/flights/{flights[0].id}")
    assert one.status_code == 200 and Flight.model_validate(one.json()) == flights[0]
    assert client.get("/api/flights/SIM-999").status_code == 404
    assert client.get("/api/flights/nope").status_code == 404


def test_api_503_before_first_cycle_for_flights() -> None:
    client = _client(MemoryCycleStore(), NOW)
    assert client.get("/api/flights").status_code == 503
    assert client.get("/api/flights/SIM-101").status_code == 503


def test_dead_worker_turns_every_served_flight_red() -> None:
    wall = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
    mem = _replay_store(wall)
    stored = mem.latest()
    assert stored is not None and stored.flights
    late = _client(mem, wall + timedelta(hours=3))
    body = late.get("/api/flights").json()
    assert body and all(f["status"] == "red" for f in body)
    assert all(f["sim"] is True for f in body)


def test_stored_green_flight_is_not_trusted_when_statuses_say_red() -> None:
    wall = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
    mem = _replay_store(wall)
    stored = mem.latest()
    assert stored is not None
    forged = [f.model_copy(update={"status": "green"}) for f in stored.flights]
    mem.put(stored.model_copy(update={"flights": forged, "statuses": []}))
    body = _client(mem, wall + timedelta(seconds=30)).get("/api/flights").json()
    assert all(f["status"] == "red" for f in body)


def test_empty_flights_without_an_error_is_still_503() -> None:
    wall = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
    mem = _replay_store(wall)
    stored = mem.latest()
    assert stored is not None
    mem.put(stored.model_copy(update={"flights": [], "flights_error": None}))
    client = _client(mem, wall + timedelta(seconds=30))
    assert client.get("/api/flights").status_code == 503
    assert client.get("/api/flights/SIM-101").status_code == 503


def test_load_routes_rejects_a_route_whose_legs_do_not_connect(tmp_path: Path) -> None:
    corridor = tmp_path / "corridor"
    shutil.copytree(REPO_ROOT / "data" / "corridor", corridor)
    routes = json.loads((corridor / "routes.geojson").read_text())
    for feat in routes["features"]:
        if feat["properties"]["id"] == "ORL-TPA":
            feat["properties"]["segments"][1]["forward"] = False  # flies ISM-STX backwards
    (corridor / "routes.geojson").write_text(json.dumps(routes))
    with pytest.raises(ValueError, match="does not connect"):
        load_routes(tmp_path)


def test_failed_schedule_is_503_not_an_empty_day() -> None:
    wall = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
    mem = _replay_store(wall)
    stored = mem.latest()
    assert stored is not None
    mem.put(stored.model_copy(update={"flights": [], "flights_error": "flight schedule failed"}))
    r = _client(mem, wall + timedelta(seconds=30)).get("/api/flights")
    assert r.status_code == 503 and "failed" in r.json()["detail"]


def test_corridor_carries_flights_and_old_results_default_empty() -> None:
    wall = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
    client = _client(_replay_store(wall), wall + timedelta(seconds=30))
    body = CycleResult.model_validate(client.get("/api/corridor").json())
    assert len(body.flights) == th.DEMO_FLIGHTS_PER_DAY.value
    legacy = body.model_dump(mode="json", exclude={"flights", "flights_error"})
    assert CycleResult.model_validate(legacy).flights == []
