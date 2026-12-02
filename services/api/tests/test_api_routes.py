"""Route contract tests (TestClient, no network): API vs worker roles, 503, layers, switches."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from skycheck.api.main import create_app
from skycheck.clock import FixedClock
from skycheck.config import REPO_ROOT, Settings
from skycheck.contracts import CycleResult, SwitchState
from skycheck.ingest.sources import ReplaySource
from skycheck.store.cycle_store import (
    GcsCycleStore,
    LocalCycleStore,
    MemoryCycleStore,
    make_cycle_store,
)

FIX = REPO_ROOT / "data" / "fixtures" / "recordings"
NOW = datetime(2026, 11, 26, 8, 0, tzinfo=UTC)


def worker(store: MemoryCycleStore | None = None) -> tuple[TestClient, MemoryCycleStore]:
    store = store or MemoryCycleStore()
    settings = Settings(skycheck_role="worker", skycheck_source="replay")
    app = create_app(
        settings, FixedClock(NOW), store, ReplaySource(FIX), wall_clock=FixedClock(NOW)
    )
    return TestClient(app), store


def api(store: MemoryCycleStore, clock: FixedClock | None = None) -> TestClient:
    settings = Settings(skycheck_role="api")
    return TestClient(create_app(settings, clock or FixedClock(NOW), store))


def test_api_503_before_first_cycle() -> None:
    client = api(MemoryCycleStore())
    for path in ("/api/corridor", "/api/freshness"):
        r = client.get(path)
        assert r.status_code == 503 and "no cycle" in r.json()["detail"]


def test_worker_cycle_then_api_serves_it() -> None:
    wc, store = worker()
    r = wc.post("/internal/cycle")
    assert r.status_code == 200
    summary = r.json()
    assert "metar" in summary["feeds_ok"] and summary["source"] == "replay"
    client = api(store)
    corridor = client.get("/api/corridor")
    assert corridor.status_code == 200
    body = CycleResult.model_validate(corridor.json())
    assert len(body.stations) == 9
    assert {st.segment_id for st in body.statuses} == {s.segment_id for s in body.segments}
    assert all(st.color != "green" for st in body.statuses)  # no forecast model yet
    fresh = client.get("/api/freshness").json()
    assert {f["feed"] for f in fresh} == {
        "metar",
        "taf",
        "pirep",
        "cwa",
        "gairmet",
        "traffic",
        "airspace",
    }


def test_freshness_age_is_recomputed_against_the_clock() -> None:
    wc, store = worker()
    wc.post("/internal/cycle")
    fresh_now = {f["feed"]: f for f in api(store).get("/api/freshness").json()}
    later = FixedClock(NOW + timedelta(minutes=30))
    fresh_late = {f["feed"]: f for f in api(store, later).get("/api/freshness").json()}
    assert fresh_late["metar"]["age_s"] == fresh_now["metar"]["age_s"] + 1800
    assert fresh_late["metar"]["stale"] is True


@pytest.mark.parametrize("name", ["corridor", "entry_exit", "airspace", "troutes"])
def test_layers_serve_committed_geojson(name: str) -> None:
    r = api(MemoryCycleStore()).get(f"/api/layers/{name}")
    assert r.status_code == 200 and r.json()["type"] == "FeatureCollection"


@pytest.mark.parametrize("name", ["nope", "stations", "..%2Fstations.json", "routes"])
def test_layers_unknown_is_404_and_never_a_path(name: str) -> None:
    assert api(MemoryCycleStore()).get(f"/api/layers/{name}").status_code == 404


def test_roles_do_not_mix() -> None:
    wc, store = worker()
    ac = api(store)
    assert wc.get("/api/corridor").status_code == 404
    assert wc.get("/api/freshness").status_code == 404
    assert wc.get("/api/layers/corridor").status_code == 404
    assert ac.post("/internal/cycle").status_code == 404
    assert ac.post("/internal/feeds/metar/disable").status_code == 404
    assert ac.post("/internal/stations/KLAL/disable").status_code == 404


def test_station_disable_persists_and_turns_station_missing() -> None:
    wc, store = worker()
    for icao in ("KLAL", "KGIF", "KBOW"):
        r = wc.post(f"/internal/stations/{icao}/disable")
        assert r.status_code == 200
    assert store.switches.stations == ["KBOW", "KGIF", "KLAL"]
    wc.post("/internal/cycle")
    missing = {s.icao for s in store.latest().stations if s.missing}  # type: ignore[union-attr]
    assert {"KLAL", "KGIF", "KBOW"} <= missing

    # a fresh worker instance (new Source, same store) still honors the switches
    wc2, _ = worker(store)
    wc2.post("/internal/cycle")
    assert "KLAL" in {s.icao for s in store.latest().stations if s.missing}  # type: ignore[union-attr]

    assert wc2.post("/internal/stations/KLAL/enable").json()["stations"] == ["KBOW", "KGIF"]
    wc2.post("/internal/cycle")
    assert "KLAL" not in {s.icao for s in store.latest().stations if s.missing}  # type: ignore[union-attr]


def test_feed_disable_fails_the_feed_explicitly() -> None:
    wc, store = worker()
    assert wc.post("/internal/feeds/metar/disable").json()["feeds"] == ["metar"]
    wc.post("/internal/cycle")
    latest = store.latest()
    assert latest is not None
    metar = next(f for f in latest.feeds if f.feed == "metar")
    assert not metar.ok and metar.stale and "disabled" in (metar.error or "")
    assert all(s.missing for s in latest.stations)
    assert wc.post("/internal/feeds/metar/enable").json()["feeds"] == []


def test_unknown_feed_or_station_switch_is_rejected() -> None:
    wc, _ = worker()
    assert wc.post("/internal/feeds/bogus/disable").status_code == 422
    assert wc.post("/internal/stations/KJFK/disable").status_code == 404
    assert wc.post("/internal/stations/XX/disable").status_code == 404


def test_openapi_has_every_route() -> None:
    paths = api(MemoryCycleStore()).get("/openapi.json").json()["paths"]
    assert {"/api/corridor", "/api/freshness", "/api/layers/{name}"} <= set(paths)
    wpaths = worker()[0].get("/openapi.json").json()["paths"]
    assert "/internal/cycle" in wpaths and "/internal/stations/{icao}/disable" in wpaths


def test_store_read_failure_is_503_not_empty() -> None:
    class Broken(MemoryCycleStore):
        def latest(self) -> CycleResult | None:
            raise OSError("gcs down")

    assert api(Broken()).get("/api/corridor").status_code == 503


# ------------------------------------------------------------------ stores
def test_local_store_roundtrip_and_switches(tmp_path: Path) -> None:
    wc, mem = worker()
    wc.post("/internal/cycle")
    result = mem.latest()
    assert result is not None
    store = LocalCycleStore(tmp_path / "c")
    assert store.latest() is None and store.load_switches() == SwitchState()
    store.put(result)
    store.save_switches(SwitchState(feeds=["traffic"], stations=["KLAL"]))
    assert store.latest() == result
    assert store.load_switches().stations == ["KLAL"]


class FakeBlob:
    def __init__(self, objects: dict[str, str], name: str) -> None:
        self.objects, self.name = objects, name

    def exists(self) -> bool:
        return self.name in self.objects

    def download_as_text(self) -> str:
        return self.objects[self.name]

    def upload_from_string(self, text: str, content_type: str) -> None:
        assert content_type == "application/json"
        self.objects[self.name] = text


class FakeClient:
    def __init__(self) -> None:
        self.objects: dict[str, str] = {}
        self.bucket_name = ""

    def bucket(self, name: str) -> Any:
        self.bucket_name = name
        outer = self

        class B:
            def blob(self, key: str) -> FakeBlob:
                return FakeBlob(outer.objects, key)

        return B()


def test_gcs_store_uses_the_documented_objects() -> None:
    wc, mem = worker()
    wc.post("/internal/cycle")
    result = mem.latest()
    assert result is not None
    client = FakeClient()
    store = GcsCycleStore("proj-skycheck", client)
    assert store.latest() is None and store.load_switches() == SwitchState()
    store.put(result)
    store.save_switches(SwitchState(stations=["KLAL"]))
    assert client.bucket_name == "proj-skycheck"
    assert set(client.objects) == {"cycles/latest.json", "cycles/switches.json"}
    assert store.latest() == result and store.load_switches().stations == ["KLAL"]


def test_store_selection_follows_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    local = make_cycle_store(Settings(data_dir=tmp_path))
    assert isinstance(local, LocalCycleStore)
    # gcs requested without a project falls back to local
    assert isinstance(
        make_cycle_store(Settings(data_dir=tmp_path, skycheck_store="gcs", gcp_project=None)),
        LocalCycleStore,
    )
    seen: list[str] = []

    class Spy:
        def __init__(self, bucket: str) -> None:
            seen.append(bucket)

    monkeypatch.setattr("skycheck.store.cycle_store.GcsCycleStore", Spy)
    make_cycle_store(Settings(data_dir=tmp_path, skycheck_store="gcs", gcp_project="p1"))
    assert seen == ["p1-skycheck"]


def test_local_scheduler_only_runs_when_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[int] = []

    class FakeScheduler:
        def add_job(self, fn: Any, trigger: str, minutes: int) -> None:
            assert trigger == "interval" and minutes == 5

        def start(self) -> None:
            started.append(1)

        def shutdown(self, wait: bool) -> None:
            started.append(-1)

    monkeypatch.setattr("apscheduler.schedulers.background.BackgroundScheduler", FakeScheduler)
    for flag, expected in ((False, []), (True, [1, -1])):
        started.clear()
        settings = Settings(skycheck_role="worker", skycheck_local_scheduler=flag)
        app = create_app(settings, FixedClock(NOW), MemoryCycleStore(), ReplaySource(FIX))
        with TestClient(app):
            pass
        assert started == expected


def test_corridor_layer_merges_segments_and_waypoint_points() -> None:
    fc = api(MemoryCycleStore()).get("/api/layers/corridor").json()
    lines = [f for f in fc["features"] if f["geometry"]["type"] == "LineString"]
    pts = [f for f in fc["features"] if f["geometry"]["type"] == "Point"]
    assert {f["properties"]["id"] for f in lines} >= {"LAL-TPA", "LAL-STX", "ISM-MCO"}
    assert {"STX", "TPA", "LAL"} <= {f["properties"]["ident"] for f in pts}
    stx = next(f for f in pts if f["properties"]["ident"] == "STX")
    assert len(stx["geometry"]["coordinates"]) == 2
    ee = api(MemoryCycleStore()).get("/api/layers/entry_exit").json()
    assert ee == json.loads((REPO_ROOT / "data/corridor/entry_exit.geojson").read_text())


def test_replay_result_ages_by_wall_time_not_replay_time() -> None:
    """Replay clock is days behind the wall clock; the API must not call everything stale."""
    replay_t = datetime(2026, 11, 26, 8, 0, tzinfo=UTC)
    wall_written = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)  # worker wrote it "now" on the wall
    mem = MemoryCycleStore()
    wc = TestClient(
        create_app(
            Settings(skycheck_role="worker", skycheck_source="replay"),
            FixedClock(replay_t),
            mem,
            ReplaySource(FIX),
            wall_clock=FixedClock(wall_written),
        )
    )
    wc.post("/internal/cycle")
    assert mem.latest() is not None and mem.latest().written_at == wall_written  # type: ignore[union-attr]
    fresh = api(mem, FixedClock(wall_written + timedelta(seconds=60))).get("/api/freshness").json()
    by = {f["feed"]: f for f in fresh}
    assert by["metar"]["stale"] is False and by["traffic"]["stale"] is False
    assert by["traffic"]["age_s"] < 300
    # wall time moves past the thresholds: traffic goes stale first (replay limit 576 s,
    # ADR 0006), then the rest
    t6 = api(mem, FixedClock(wall_written + timedelta(minutes=6))).get("/api/freshness").json()
    assert {f["feed"]: f["stale"] for f in t6}["traffic"] is False  # inside the allowance
    t = api(mem, FixedClock(wall_written + timedelta(minutes=10))).get("/api/freshness").json()
    by = {f["feed"]: f for f in t}
    assert by["traffic"]["stale"] is True and by["metar"]["stale"] is False
    late = api(mem, FixedClock(wall_written + timedelta(minutes=20))).get("/api/freshness").json()
    assert {f["feed"]: f["stale"] for f in late}["metar"] is True


def test_cold_start_resumes_replay_time_without_going_backwards() -> None:
    from skycheck.api.runtime import WorkerRuntime

    mem = MemoryCycleStore()
    settings = Settings(
        skycheck_role="worker", skycheck_source="replay", data_dir=REPO_ROOT / "data"
    )
    wall0 = FixedClock(datetime(2030, 1, 1, 12, 0, tzinfo=UTC))
    first = WorkerRuntime.from_settings(settings, store=mem, wall_clock=wall0)
    r1 = first.run_once()
    wall0.advance(minutes=5)  # new instance, 5 wall minutes later
    second = WorkerRuntime.from_settings(settings, store=mem, wall_clock=wall0)
    r2 = second.run_once()
    assert r2.valid_at >= r1.valid_at
    assert (r2.valid_at - r1.valid_at).total_seconds() >= 300


def test_worker_survives_unreadable_previous_result(tmp_path) -> None:  # type: ignore[no-untyped-def]
    from skycheck.api.runtime import previous_or_none
    from skycheck.store.cycle_store import LocalCycleStore

    store = LocalCycleStore(tmp_path)
    (tmp_path / "latest.json").write_text('{"cycle_id": "old-format"}')
    assert previous_or_none(store) is None


# ---------------------------------------------------------------- M2: served statuses age


def _replay_store() -> tuple[MemoryCycleStore, datetime]:
    wall_written = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)
    mem = MemoryCycleStore()
    TestClient(
        create_app(
            Settings(skycheck_role="worker", skycheck_source="replay"),
            FixedClock(NOW),
            mem,
            ReplaySource(FIX),
            wall_clock=FixedClock(wall_written),
        )
    ).post("/internal/cycle")
    return mem, wall_written


def _served(mem: MemoryCycleStore, at: datetime) -> CycleResult:
    return CycleResult.model_validate(api(mem, FixedClock(at)).get("/api/corridor").json())


def test_dead_worker_turns_served_traffic_then_everything_red() -> None:
    mem, written = _replay_store()
    stored = mem.latest()
    assert stored is not None
    fresh = _served(mem, written + timedelta(seconds=60))
    assert fresh.statuses == stored.statuses  # within limits nothing is added
    assert {st.traffic_color for st in fresh.statuses} == {"yellow"}

    traffic = next(f for f in stored.feeds if f.feed == "traffic")
    assert traffic.last_success_at is not None
    age_at_cycle = (stored.valid_at - traffic.last_success_at).total_seconds()
    assert age_at_cycle > 60  # the recording is already old: the reason for ADR 0006
    # A whole 5-min interval (plus a 60 s margin) stays clear in replay: no flicker.
    clear = _served(mem, written + timedelta(seconds=360))
    assert {st.traffic_color for st in clear.statuses} == {"yellow"}
    red_after = 360 + 216 - age_at_cycle  # replay limit minus age at cycle
    t = _served(mem, written + timedelta(seconds=red_after + 1))
    for st in t.statuses:
        assert st.traffic_color == "red" and st.color == "red"
        assert any(h.rule_id == "NO_DATA" and "traffic data is" in h.message for h in st.hits)
        assert any("replay recording allowance" in h.message for h in st.hits)
        assert not any("metar data is" in h.message for h in st.hits)

    late = _served(mem, written + timedelta(minutes=16))
    assert all(f.stale for f in late.feeds if f.feed != "airspace")  # feeds re-aged too
    for st in late.statuses:
        assert st.weather_color == "red" and st.traffic_color == "red"
        assert any("metar data is" in h.message for h in st.hits)

    hours = _served(mem, written + timedelta(hours=3))
    assert all(st.color == "red" for st in hours.statuses)


def test_reader_clock_far_behind_writer_is_red() -> None:
    mem, written = _replay_store()
    skewed = _served(mem, written - timedelta(minutes=5))
    assert all(st.weather_color == "red" and st.traffic_color == "red" for st in skewed.statuses)


def test_stored_result_without_statuses_is_served_red() -> None:
    mem, written = _replay_store()
    stored = mem.latest()
    assert stored is not None
    mem.put(stored.model_copy(update={"statuses": stored.statuses[1:]}))
    served = _served(mem, written + timedelta(seconds=60))
    assert [s.segment_id for s in served.statuses] == [s.segment_id for s in served.segments]
    dropped = served.statuses[0]
    assert dropped.color == "red" and dropped.hits[0].rule_id == "NO_DATA"
    assert dropped.missing_stations == sorted(dropped.stations)


def test_demo_step_5_lakeland_stations_off_reds_their_segments() -> None:
    wc, store = worker()
    for icao in ("KLAL", "KGIF", "KBOW"):
        wc.post(f"/internal/stations/{icao}/disable")
    wc.post("/internal/cycle")
    by = {st.segment_id: st for st in store.latest().statuses}  # type: ignore[union-attr]
    for seg in ("LAL-TPA", "LAL-STX", "ISM-STX"):
        assert by[seg].color == "red" and "KLAL" in by[seg].missing_stations
    assert by["LAL-STX"].missing_stations == ["KBOW", "KGIF", "KLAL"]
    assert by["ISM-MCO"].missing_stations == []


def test_served_metar_ages_with_wall_time() -> None:
    """KBOW is 89 min old at cycle time; 2 min of wall time later LAL-STX is served red."""
    mem, written = _replay_store()
    stored = mem.latest()
    assert stored is not None
    stations = [
        s.model_copy(update={"observed_at": stored.valid_at - timedelta(minutes=89)})
        if s.icao == "KBOW"
        else s
        for s in stored.stations
    ]
    mem.put(stored.model_copy(update={"stations": stations}))
    by = {st.segment_id: st for st in _served(mem, written + timedelta(minutes=2)).statuses}
    for seg in ("LAL-STX", "ISM-STX"):
        assert "KBOW" in by[seg].missing_stations and by[seg].weather_color == "red"
        assert any("KBOW METAR is 91 min old" in h.message for h in by[seg].hits)
    assert "KBOW" not in by["ISM-MCO"].missing_stations


def test_corridor_serving_error_is_503_never_stored_colors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import skycheck.api.main as main_mod

    mem, written = _replay_store()

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(main_mod, "serve_statuses", boom)
    r = api(mem, FixedClock(written + timedelta(seconds=60))).get("/api/corridor")
    assert r.status_code == 503


@pytest.mark.parametrize("keep", [0, 3])
def test_segments_missing_from_stored_result_are_served_red(keep: int) -> None:
    mem, written = _replay_store()
    stored = mem.latest()
    assert stored is not None
    mem.put(
        stored.model_copy(
            update={"segments": stored.segments[:keep], "statuses": stored.statuses[:keep]}
        )
    )
    served = _served(mem, written + timedelta(seconds=60))
    assert [s.segment_id for s in served.segments] == [s.segment_id for s in stored.segments]
    assert [s.segment_id for s in served.statuses] == [s.segment_id for s in stored.segments]
    for st in served.statuses[keep:]:
        assert st.color == "red" and st.hits[0].rule_id == "NO_DATA"


def test_corrupt_naive_written_at_is_503_not_500() -> None:
    mem, written = _replay_store()
    stored = mem.latest()
    assert stored is not None
    mem.put(stored.model_construct(**{**dict(stored), "written_at": written.replace(tzinfo=None)}))
    r = api(mem, FixedClock(written + timedelta(seconds=60))).get("/api/corridor")
    assert r.status_code == 503


def test_reader_clock_behind_writer_serves_every_segment_red() -> None:
    mem, written = _replay_store()
    served = _served(mem, written - timedelta(seconds=6))
    assert all(st.color == "red" and st.traffic_color == "red" for st in served.statuses)


def test_live_result_keeps_the_strict_traffic_limit() -> None:
    """The allowance follows the stored cycle's source: a live result stays at 360 s."""
    mem, written = _replay_store()
    stored = mem.latest()
    assert stored is not None
    mem.put(stored.model_copy(update={"source": "live"}))
    traffic = next(f for f in stored.feeds if f.feed == "traffic")
    assert traffic.last_success_at is not None
    age_at_cycle = (stored.valid_at - traffic.last_success_at).total_seconds()
    t = _served(mem, written + timedelta(seconds=360 - age_at_cycle + 1))
    assert {st.traffic_color for st in t.statuses} == {"red"}
    assert not any("allowance" in h.message for st in t.statuses for h in st.hits)


@pytest.mark.parametrize("kind", ["replay", "live"])
@pytest.mark.parametrize("served_age", [359, 361, 575, 577])
def test_top_bar_and_map_agree_on_traffic(kind: str, served_age: int) -> None:
    """/api/freshness `stale` == /api/corridor traffic red, at every boundary, in both modes."""
    mem, written = _replay_store()
    stored = mem.latest()
    assert stored is not None
    if kind == "live":
        mem.put(stored.model_copy(update={"source": "live"}))
    traffic = next(f for f in stored.feeds if f.feed == "traffic")
    assert traffic.last_success_at is not None
    age_at_cycle = (stored.valid_at - traffic.last_success_at).total_seconds()
    at = written + timedelta(seconds=served_age - age_at_cycle)
    client = api(mem, FixedClock(at))
    fresh = {f["feed"]: f for f in client.get("/api/freshness").json()}["traffic"]
    corridor = CycleResult.model_validate(client.get("/api/corridor").json())
    limit = 576 if kind == "replay" else 360
    assert fresh["max_age_s"] == limit
    assert fresh["stale"] is (served_age > limit)
    assert {st.traffic_color == "red" for st in corridor.statuses} == {fresh["stale"]}


def test_raw_serves_the_original_record_from_the_latest_cycle() -> None:
    wc, store = worker()
    assert wc.post("/internal/cycle").status_code == 200
    client = api(store)
    latest = store.latest()
    assert latest is not None
    station = next(s for s in latest.stations if s.raw_ref and not s.missing)
    res = client.get(f"/api/raw/{station.raw_ref}")
    assert res.status_code == 200
    body = res.json()
    assert body["ref"] == station.raw_ref and body["feed"] == "metar"
    assert body["text"] == station.raw_text and body["sim"] is False
    assert client.get("/api/raw/metar:KXXX:nope").status_code == 404


def test_raw_is_503_before_the_first_cycle() -> None:
    assert api(MemoryCycleStore()).get("/api/raw/metar:KLAL:x").status_code == 503
