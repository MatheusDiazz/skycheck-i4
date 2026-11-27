"""M9 back end: accuracy, replay control, alternatives, decision PDF. No network.

The weather comes from the committed demo-day pack (18 June 2026) replayed at 17:30Z, where the
afternoon has some yellow flights that have a green alternative. Cycles run once per module.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from skycheck.api.alternatives import AlternativeEvaluator, route_segments
from skycheck.api.main import create_app
from skycheck.api.runtime import WorkerRuntime
from skycheck.clock import FixedClock
from skycheck.config import REPO_ROOT, Settings
from skycheck.contracts import (
    CycleResult,
    Flight,
    ReplayRequest,
    SwitchState,
)
from skycheck.core.alternatives import suggest
from skycheck.hashing import sha256_of
from skycheck.sim.schedule import load_corridor
from skycheck.store.cycle_store import LocalCycleStore, MemoryCycleStore
from skycheck.store.db import make_engine
from skycheck.store.repo import Repository
from tests.decision_world import fake_writer

DATA = REPO_ROOT / "data"
START = "2026-06-18T17:30:00+00:00"
API_SETTINGS = Settings(skycheck_role="api", database_url="sqlite:///:memory:")


def worker_settings(start: str = START) -> Settings:
    return Settings(
        skycheck_role="worker",
        skycheck_source="replay",
        skycheck_replay_date=start[:10],
        skycheck_replay_start=start,
    )


@pytest.fixture(scope="module")
def cycle() -> CycleResult:
    runtime = WorkerRuntime.from_settings(worker_settings(), store=MemoryCycleStore())
    return runtime.run_once()


def api(
    res: CycleResult | None,
    settings: Settings = API_SETTINGS,
    store: MemoryCycleStore | None = None,
    **kw: Any,
) -> tuple[TestClient, MemoryCycleStore, Repository]:
    store = store or MemoryCycleStore()
    if res is not None:
        store.put(res)
    repo = Repository(make_engine(settings))
    clock = FixedClock(res.written_at if res is not None else datetime(2026, 6, 18, tzinfo=UTC))
    app = create_app(settings, clock, store, repo=repo, briefing_writer=fake_writer, **kw)
    return TestClient(app), store, repo


def yellow_flight_with_options(c: TestClient) -> tuple[dict[str, Any], dict[str, Any]]:
    for f in c.get("/api/flights").json():
        if f["flight"]["status"] == "yellow" and f["flight"]["state"] == "scheduled":
            r = c.post(f"/api/flights/{f['flight']['id']}/alternatives", json={})
            if r.json()["options"]:
                return f, r.json()
    raise AssertionError("no yellow flight with an alternative in the demo cycle")


# ------------------------------------------------------------ accuracy
def test_accuracy_serves_the_committed_results() -> None:
    c, *_ = api(None)
    r = c.get("/api/accuracy")
    assert r.status_code == 200
    ids = [e["id"] for e in r.json()["evals"]]
    assert {"weather", "briefing", "traffic_model"} <= set(ids)
    for e in r.json()["evals"]:
        assert e["file"].startswith("evals/results/") and isinstance(e["metrics"], list)


def test_accuracy_with_no_result_files_is_an_empty_report(tmp_path: Any) -> None:
    c, *_ = api(None, Settings(skycheck_role="api", evals_dir=tmp_path))
    assert c.get("/api/accuracy").json() == {"evals": []}


# ------------------------------------------------------------ replay
def test_replay_state_from_the_latest_cycle(cycle: CycleResult) -> None:
    c, *_ = api(cycle)
    s = c.get("/api/replay").json()
    assert s["mode"] == "replay" and s["date"] == "2026-06-18"
    assert {"2026-06-18", "2026-11-26"} <= set(s["available_dates"])
    assert datetime.fromisoformat(s["now"]) == cycle.valid_at


def test_replay_state_before_any_cycle_uses_the_environment() -> None:
    c, *_ = api(None, Settings(skycheck_role="api", skycheck_replay_date="2026-11-26"))
    s = c.get("/api/replay").json()
    assert s["mode"] == "replay" and s["date"] == "2026-11-26"


def test_replay_post_stores_the_selection_and_pings_the_worker(cycle: CycleResult) -> None:
    pings: list[int] = []
    c, store, _ = api(cycle, worker_ping=lambda: bool(pings.append(1)) or True)
    r = c.post("/api/replay", json={"date": "2026-11-26", "speed": 4, "start_at": None})
    assert r.status_code == 200, r.text
    s = r.json()
    assert (s["mode"], s["date"], s["speed"]) == ("replay", "2026-11-26", 4.0)
    assert store.replay == ReplayRequest(date="2026-11-26", speed=4.0)
    assert pings == [1]
    assert c.get("/api/replay").json()["date"] == "2026-11-26"  # survives a new request


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({"date": "2026-06-18", "speed": 11}, 422),
        ({"date": "2026-06-18", "speed": 0.5}, 422),
        ({"date": "2031-01-01", "speed": 1}, 422),
        ({"date": "yesterday", "speed": 1}, 422),
        ({"date": "2026-06-18", "start_at": "2026-06-19T01:00:00Z"}, 422),
        ({"date": "2026-06-18", "start_at": "2026-06-18T01:00:00"}, 422),
        ({"date": None, "speed": 1}, 409),
    ],
)
def test_replay_post_rejections_store_nothing(
    cycle: CycleResult, body: dict[str, Any], code: int
) -> None:
    c, store, _ = api(cycle)
    r = c.post("/api/replay", json=body)
    assert r.status_code == code, r.text
    assert store.replay is None
    if code == 409:
        assert "live mode not configured" in r.json()["detail"]


def test_replay_go_live_when_live_is_configured(cycle: CycleResult) -> None:
    c, store, _ = api(cycle, Settings(skycheck_role="api", skycheck_source="live"))
    r = c.post("/api/replay", json={"date": None})
    assert r.status_code == 200 and r.json()["mode"] == "live" and r.json()["date"] is None
    assert store.replay == ReplayRequest(date=None)


def test_replay_selection_is_applied_by_the_worker_and_survives_a_cold_start(
    tmp_path: Any,
) -> None:
    store = LocalCycleStore(tmp_path)
    runtime = WorkerRuntime.from_settings(worker_settings(), store=store)
    first = runtime.run_once()
    assert first.replay_date == "2026-06-18"
    store.save_replay(ReplayRequest(date="2026-11-26", speed=2.0))
    second = runtime.run_once()  # the same process picks the choice up at its next cycle
    assert second.source == "replay" and second.replay_date == "2026-11-26"
    cold = WorkerRuntime.from_settings(worker_settings(), store=store)  # a new Cloud Run instance
    assert cold.active is not None and cold.active.skycheck_replay_date == "2026-11-26"
    assert cold.run_once().replay_date == "2026-11-26"


def test_worker_ignores_an_unreadable_selection(tmp_path: Any) -> None:
    (tmp_path / "replay.json").write_text("{not json")
    runtime = WorkerRuntime.from_settings(worker_settings(), store=LocalCycleStore(tmp_path))
    assert runtime.run_once().replay_date == "2026-06-18"


def test_ping_worker_is_best_effort() -> None:
    from skycheck.replay_control import ping_worker

    assert ping_worker(Settings(worker_url=None)) is False
    calls: list[str] = []

    class Ok:
        def raise_for_status(self) -> None:
            return None

    def post(url: str, **_: Any) -> Ok:
        calls.append(url)
        return Ok()

    def boom(url: str, **_: Any) -> Ok:
        raise TimeoutError

    s = Settings(worker_url="http://worker.local/")
    assert ping_worker(s, post) is True and calls == ["http://worker.local/internal/cycle"]
    assert ping_worker(s, boom) is False


# ------------------------------------------------------------ alternatives
def test_alternatives_404_and_503() -> None:
    c, *_ = api(None)
    assert c.post("/api/flights/SIM-101/alternatives", json={}).status_code == 503


def test_alternatives_unknown_flight_404(cycle: CycleResult) -> None:
    c, *_ = api(cycle)
    assert c.post("/api/flights/NOPE/alternatives", json={}).status_code == 404


def test_alternatives_are_green_proposals_and_write_nothing(cycle: CycleResult) -> None:
    c, _, repo = api(cycle)
    flight, alt = yellow_flight_with_options(c)
    assert 1 <= len(alt["options"]) <= 2 and alt["flight_id"] == flight["flight"]["id"]
    for o in alt["options"]:
        assert o["status"] == "green" and o["timings"] and o["fact_ids"]
    assert repo.list_decisions() == []  # rule 6: only proposes
    after = c.get(f"/api/flights/{alt['flight_id']}").json()
    assert after["flight"]["state"] == "scheduled" and after["flight"]["status"] == "yellow"
    again = c.post(f"/api/flights/{alt['flight_id']}/alternatives", json={}).json()
    assert again == alt  # deterministic for the same cycle


def test_alternative_segments_use_mco_tix_for_the_alternate_destination() -> None:
    corridor = load_corridor(DATA)
    base = Flight(
        id="SIM-1",
        route_id="ORL-SPC",
        origin="ORL",
        destination="TIX",
        departure_at=datetime(2026, 6, 18, 18, tzinfo=UTC),
        cruise_mph=150,
        cruise_alt_ft=2000,
        timings=[],
        status="red",
        state="scheduled",
    )
    assert route_segments(corridor, base) == ["MCO-TIX"]
    assert route_segments(corridor, base.model_copy(update={"destination": "SPC"})) == ["MCO-MLB"]
    tpa = base.model_copy(update={"route_id": "ORL-TPA", "destination": "TPA"})
    assert route_segments(corridor, tpa) == ["ISM-MCO", "ISM-STX", "LAL-STX", "LAL-TPA"]
    back = tpa.model_copy(update={"origin": "TPA", "destination": "ORL"})
    assert route_segments(corridor, back) == ["LAL-TPA", "LAL-STX", "ISM-STX", "ISM-MCO"]


def spc_flight(res: CycleResult, dest: str, departs: datetime) -> Flight:
    return Flight(
        id="SIM-199",
        route_id="ORL-SPC",
        origin="ORL",
        destination=dest,
        departure_at=departs,
        cruise_mph=150,
        cruise_alt_ft=2000,
        timings=[],
        status="red",
        state="scheduled",
    )


def test_evaluator_flies_mco_tix_with_its_own_timing_and_status(cycle: CycleResult) -> None:
    ev = AlternativeEvaluator(cycle, DATA)
    out = ev(spc_flight(cycle, "TIX", cycle.valid_at + timedelta(minutes=30)))
    assert [t.segment_id for t in out.timings] == ["MCO-TIX"]
    assert out.timings[0].enter_at == cycle.valid_at + timedelta(minutes=30)
    tix = next(s for s in cycle.horizons[0].statuses if s.segment_id == "MCO-TIX")
    assert out.status in ("green", "yellow", "red")
    assert out.status != "green" or tix.color == "green"  # never greener than its samples


def test_evaluator_is_never_greener_than_the_worst_sample(cycle: CycleResult) -> None:
    red = {s.segment_id for s in cycle.statuses}  # make the first sample red for MCO-MLB
    assert red
    status = next(s for s in cycle.statuses if s.segment_id == "MCO-MLB")
    reddened = status.model_copy(update={"color": "red", "weather_color": "red"})
    res = cycle.model_copy(
        update={"statuses": [reddened if s is status else s for s in cycle.statuses]}
    )
    out = AlternativeEvaluator(res, DATA)(
        spc_flight(res, "SPC", cycle.valid_at + timedelta(minutes=5))
    )
    assert out.status == "red"  # the sample at or before the entry is red


def test_evaluator_beyond_the_horizon_or_without_horizons_is_an_error(
    cycle: CycleResult,
) -> None:
    far = spc_flight(cycle, "SPC", cycle.valid_at + timedelta(minutes=178))
    with pytest.raises(RuntimeError, match="beyond"):
        AlternativeEvaluator(cycle, DATA)(far)
    bare = cycle.model_copy(update={"horizons": []})
    with pytest.raises(RuntimeError, match="no horizon"):
        AlternativeEvaluator(bare, DATA)(
            spc_flight(bare, "SPC", cycle.valid_at + timedelta(minutes=30))
        )


def future_spc(res: CycleResult) -> Flight:
    """A SIM ORL-SPC flight an hour ahead (the committed day's two ORL-SPC flights leave at
    12:00Z and 12:10Z, before the replay pack's first record, so the test builds one)."""
    return spc_flight(res, "SPC", res.valid_at + timedelta(minutes=60))


def test_failing_evaluator_gives_no_option_never_a_green_one(cycle: CycleResult) -> None:
    flight = future_spc(cycle)

    def boom(candidate: Flight) -> Flight:
        raise RuntimeError("model down")

    out = suggest(flight, cycle.valid_at, boom)
    assert out.options == [] and out.searched > 0 and out.note

    bare = cycle.model_copy(update={"horizons": []})  # the real evaluator failing the same way
    real = suggest(flight, cycle.valid_at, AlternativeEvaluator(bare, DATA))
    assert real.options == []


def mlb_red(res: CycleResult) -> CycleResult:
    """The same cycle with MCO-MLB red at every sample (MCO-TIX untouched)."""

    def redden(sts: list[Any]) -> list[Any]:
        return [
            s.model_copy(update={"color": "red", "weather_color": "red"})
            if s.segment_id == "MCO-MLB"
            else s
            for s in sts
        ]

    return res.model_copy(
        update={
            "statuses": redden(res.statuses),
            "horizons": [
                h.model_copy(update={"statuses": redden(h.statuses)}) for h in res.horizons
            ],
        }
    )


def test_alternate_destination_tix_is_offered_when_mlb_is_red(cycle: CycleResult) -> None:
    res = mlb_red(cycle)
    flight = future_spc(res)
    out = suggest(flight, res.valid_at, AlternativeEvaluator(res, DATA))
    assert out.options, out.note
    assert {o.destination for o in out.options} == {"TIX"}
    for o in out.options:
        assert o.route_id == "ORL-SPC" and o.status == "green"
        assert [t.segment_id for t in o.timings] == ["MCO-TIX"]
        assert o.fact_ids


# ------------------------------------------------------------ decision with an alternative
def brief(c: TestClient, flight_id: str) -> dict[str, Any]:
    r = c.get(f"/api/flights/{flight_id}/briefing")
    assert r.status_code == 200, r.text
    return r.json()  # type: ignore[no-any-return]


def decide(c: TestClient, flight_id: str, view: dict[str, Any], **kw: Any) -> Any:
    body = {
        "action": "approve",
        "user": "Ana Ruiz",
        "role": "dispatcher",
        "shown_snapshot_sha256": view["snapshot_sha256"],
        **kw,
    }
    return c.post(f"/api/flights/{flight_id}/decisions", json=body)


def test_decision_accepts_a_suggested_alternative_and_stores_it(cycle: CycleResult) -> None:
    c, _, repo = api(cycle)
    flight, alt = yellow_flight_with_options(c)
    fid = flight["flight"]["id"]
    opt = alt["options"][0]
    view = brief(c, fid)
    # a plain approve on yellow needs a reason; with the green alternative it does not
    assert decide(c, fid, view).status_code == 422
    r = decide(
        c,
        fid,
        view,
        alternative={"departure_at": opt["departure_at"], "destination": opt["destination"]},
    )
    assert r.status_code == 200, r.text
    stored = repo.list_decisions()[0]
    assert stored.request.alternative is not None
    assert stored.request.alternative.destination == opt["destination"]
    assert stored.request.alternative.departure_at == datetime.fromisoformat(opt["departure_at"])
    assert stored.snapshot.flight.status == "yellow"  # the snapshot is what the dispatcher saw
    assert stored.snapshot_sha256 == sha256_of(stored.snapshot)


def test_decision_rejects_an_alternative_the_server_does_not_suggest(cycle: CycleResult) -> None:
    c, _, repo = api(cycle)
    flight, alt = yellow_flight_with_options(c)
    fid = flight["flight"]["id"]
    opt = alt["options"][0]
    view = brief(c, fid)
    other = datetime.fromisoformat(opt["departure_at"]) + timedelta(minutes=7)
    for bad in (
        {"departure_at": other.isoformat(), "destination": opt["destination"]},
        {"departure_at": opt["departure_at"], "destination": "XXX"},
    ):
        r = decide(c, fid, view, alternative=bad)
        assert r.status_code == 422 and "not one of the options" in r.json()["detail"]
    held = decide(
        c,
        fid,
        view,
        action="hold",
        hold_reason_code="weather_at_eta",
        alternative={"departure_at": opt["departure_at"], "destination": opt["destination"]},
    )
    assert held.status_code == 422
    assert repo.list_decisions() == []


def test_override_cannot_carry_an_alternative(cycle: CycleResult) -> None:
    c, _, repo = api(cycle)
    flight, alt = yellow_flight_with_options(c)
    fid = flight["flight"]["id"]
    opt = alt["options"][0]
    r = decide(
        c,
        fid,
        brief(c, fid),
        action="override_approve",
        reason="x",
        confirmed_by="Dana Lee",
        confirmed_by_role="supervisor",
        alternative={"departure_at": opt["departure_at"], "destination": opt["destination"]},
    )
    assert r.status_code == 422 and repo.list_decisions() == []


# ------------------------------------------------------------ report.pdf
def test_report_pdf_has_the_decision_the_hash_and_the_banner(cycle: CycleResult) -> None:
    c, _, repo = api(cycle)
    flight, alt = yellow_flight_with_options(c)
    fid = flight["flight"]["id"]
    opt = alt["options"][0]
    view = brief(c, fid)
    d = decide(
        c,
        fid,
        view,
        alternative={"departure_at": opt["departure_at"], "destination": opt["destination"]},
    ).json()
    r = c.get(f"/api/flights/{fid}/report.pdf", params={"decision_id": d["id"]})
    assert r.status_code == 200 and r.headers["content-type"] == "application/pdf"
    body = r.content
    assert body.startswith(b"%PDF") and len(body) < 200_000
    text = body.decode("latin-1")
    for needle in (
        d["snapshot_sha256"],
        "Recomputed hash matches: YES",
        "PROTOTYPE - NOT FOR REAL FLIGHT DECISIONS",
        "[SIM]",
        fid,
        "Ana Ruiz",
        "Alternative approved",
        "Fact list as shown" if view["snapshot"]["briefing"]["fallback"] else "Briefing as shown",
    ):
        assert needle in text, needle
    assert text.count("Sources") >= 1 and "observed" in text
    assert repo.list_decisions()[0].id == d["id"]


def test_report_pdf_404s(cycle: CycleResult) -> None:
    c, *_ = api(cycle)
    flight, _alt = yellow_flight_with_options(c)
    fid = flight["flight"]["id"]
    assert (
        c.get(f"/api/flights/{fid}/report.pdf", params={"decision_id": "D-nope"}).status_code == 404
    )
    view = brief(c, fid)
    d = decide(c, fid, view, reason="visibility is fine at the ETA").json()
    other = next(
        f["flight"]["id"] for f in c.get("/api/flights").json() if f["flight"]["id"] != fid
    )
    assert (
        c.get(f"/api/flights/{other}/report.pdf", params={"decision_id": d["id"]}).status_code
        == 404
    )
    assert c.get(f"/api/flights/{fid}/report.pdf").status_code == 422  # decision_id is required


def test_report_pdf_flags_a_snapshot_that_no_longer_matches_its_hash(cycle: CycleResult) -> None:
    from skycheck.api.report import render_report

    c, _, repo = api(cycle)
    flight, _alt = yellow_flight_with_options(c)
    fid = flight["flight"]["id"]
    d = decide(c, fid, brief(c, fid), reason="reviewed, fine").json()
    stored = repo.list_decisions()[0]
    forged = stored.model_copy(update={"snapshot_sha256": "0" * 64})
    assert b"Recomputed hash matches: NO - MISMATCH" in render_report(forged, cycle.written_at)
    assert d["id"] == stored.id


# ------------------------------------------------------------ demo step 5: station outage
def test_disabling_the_lakeland_stations_turns_three_segments_red_no_data() -> None:
    store = MemoryCycleStore()
    app = create_app(
        worker_settings(), store=store, wall_clock=FixedClock(datetime(2026, 6, 18, 17, tzinfo=UTC))
    )
    wc = TestClient(app)
    assert wc.post("/internal/cycle").status_code == 200
    for icao in ("KLAL", "KGIF", "KBOW"):
        r = wc.post(f"/internal/stations/{icao}/disable")
        assert r.status_code == 200
    assert store.switches == SwitchState(feeds=[], stations=["KBOW", "KGIF", "KLAL"])
    assert wc.post("/internal/cycle").status_code == 200
    res = store.latest()
    assert res is not None
    by_id = {s.segment_id: s for s in res.statuses}
    for sid in ("LAL-TPA", "LAL-STX", "ISM-STX"):
        st = by_id[sid]
        assert st.color == "red", sid
        assert "NO_DATA" in {h.rule_id for h in st.hits}, sid
    assert wc.post("/internal/stations/KZZZ/disable").status_code == 404
