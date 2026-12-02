"""Safety-review fixes for the M9 routes: approved alternatives, decision identity across days and
replay restarts, alternative re-verification, tamper-proof one-page PDF, request economy."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from skycheck.alerts import alternative_weather_change
from skycheck.api.main import create_app
from skycheck.api.report import render_report
from skycheck.api.runtime import WorkerRuntime
from skycheck.clock import FixedClock
from skycheck.config import REPO_ROOT, Settings
from skycheck.contracts import CycleResult, FlightSegmentTiming, ReplayRequest
from skycheck.hashing import sha256_of
from skycheck.ingest.sources import ReplaySource
from skycheck.store.cycle_store import MemoryCycleStore
from skycheck.store.db import DecisionRow, make_engine
from skycheck.store.repo import Repository, state_key
from tests.decision_world import fake_writer
from tests.test_m9_routes import (
    API_SETTINGS,
    brief,
    decide,
    mlb_red,
    worker_settings,
    yellow_flight_with_options,
)


@pytest.fixture(scope="module")
def cycle() -> CycleResult:
    return WorkerRuntime.from_settings(worker_settings(), store=MemoryCycleStore()).run_once()


def api(
    res: CycleResult, store: MemoryCycleStore | None = None, repo: Repository | None = None
) -> tuple[TestClient, MemoryCycleStore, Repository, FixedClock]:
    store = store or MemoryCycleStore()
    store.put(res)
    repo = repo or Repository(make_engine(API_SETTINGS))
    clock = FixedClock(res.written_at)
    app = create_app(API_SETTINGS, clock, store, repo=repo, briefing_writer=fake_writer)
    return TestClient(app), store, repo, clock


def approve_alternative(c: TestClient) -> tuple[str, dict[str, Any], dict[str, Any]]:
    flight, alt = yellow_flight_with_options(c)
    fid = flight["flight"]["id"]
    opt = alt["options"][0]
    r = decide(
        c,
        fid,
        brief(c, fid),
        alternative={"departure_at": opt["departure_at"], "destination": opt["destination"]},
    )
    assert r.status_code == 200, r.text
    return fid, opt, r.json()


# --- 1. the approved alternative is the flight
def test_approved_alternative_replaces_the_scheduled_flight(cycle: CycleResult) -> None:
    c, _, _, clock = api(cycle)
    fid, opt, _ = approve_alternative(c)
    d = c.get(f"/api/flights/{fid}").json()["flight"]
    assert d["state"] == "approved"
    alt = d["approved_alternative"]
    assert alt["departure_at"] == opt["departure_at"] and alt["destination"] == opt["destination"]
    assert alt["status"] == "green" and alt["timings"] and alt["decision_id"]
    assert set(alt["segment_colors"]) == {t["segment_id"] for t in alt["timings"]}
    # the scheduled departure (later than the alternative) is no longer what locks the flight:
    # once the ALTERNATIVE departs, it flies by its own timings and cannot be decided
    orig = datetime.fromisoformat(d["departure_at"])
    alt_dep = datetime.fromisoformat(alt["departure_at"])
    assert alt_dep < orig
    clock.t = clock.t + (alt_dep - cycle.valid_at) + timedelta(minutes=1)
    after = c.get(f"/api/flights/{fid}").json()["flight"]
    assert after["state"] == "airborne"  # not "approved until the original 20:15"


def test_approved_alternative_is_rechecked_on_every_cycle(cycle: CycleResult) -> None:
    c, store, _, _ = api(cycle)
    fid, _, _ = approve_alternative(c)
    assert (
        c.get(f"/api/flights/{fid}").json()["flight"]["approved_alternative"]["status"] == "green"
    )
    reddened = cycle.model_copy(
        update={
            "horizons": [
                h.model_copy(
                    update={
                        "statuses": [
                            s.model_copy(update={"color": "red", "weather_color": "red"})
                            for s in h.statuses
                        ]
                    }
                )
                for h in cycle.horizons
            ]
        }
    )
    store.put(reddened)
    d = c.get(f"/api/flights/{fid}").json()["flight"]
    assert d["approved_alternative"]["status"] == "red" and d["status"] == "red"
    assert d["state"] == "approved"  # still the human's decision; only the color moved


def test_decision_snapshot_holds_the_evaluated_alternative_and_the_pdf_prints_it(
    cycle: CycleResult,
) -> None:
    c, _, repo, _ = api(cycle)
    fid, opt, dec = approve_alternative(c)
    snap = dec["snapshot"]
    assert snap["alternative"]["option"]["departure_at"] == opt["departure_at"]
    assert set(snap["alternative"]["segment_colors"].values()) == {"green"}
    stored = repo.list_decisions()[0]
    assert stored.snapshot.alternative is not None
    assert stored.snapshot_sha256 == sha256_of(stored.snapshot) == dec["snapshot_sha256"]
    pdf = c.get(f"/api/flights/{fid}/report.pdf", params={"decision_id": dec["id"]}).content
    text = pdf.decode("latin-1")
    assert "Evaluated by the server" in text and "every segment green" in text


def test_alternative_facts_resolve_for_every_option(cycle: CycleResult) -> None:
    c, *_ = api(cycle)
    _, alt = yellow_flight_with_options(c)
    ids = {f["id"] for f in alt["facts"]}
    for o in alt["options"]:
        assert o["fact_ids"] and set(o["fact_ids"]) <= ids
        assert all(i.startswith("F-ALT-") for i in o["fact_ids"])


def test_mco_tix_alternative_facts_are_its_own(cycle: CycleResult) -> None:
    from skycheck.api.alternatives import AlternativeEvaluator
    from skycheck.core.alternatives import suggest
    from tests.test_m9_routes import DATA, future_spc

    res = mlb_red(cycle)
    out = suggest(future_spc(res), res.valid_at, AlternativeEvaluator(res, DATA))
    assert out.options
    for o in out.options:
        assert all("MCO-TIX" in i for i in o.fact_ids)
        assert set(o.fact_ids) <= {f.id for f in out.facts}


# --- 3. decisions belong to one flight on one day
def test_rehearsal_approval_does_not_survive_a_restart_of_the_same_day(
    cycle: CycleResult,
) -> None:
    c, store, repo, clock = api(cycle)
    flight, _ = yellow_flight_with_options(c)
    fid = flight["flight"]["id"]
    r = decide(c, fid, brief(c, fid), reason="rehearsal: looks fine")
    assert r.status_code == 200
    assert c.get(f"/api/flights/{fid}").json()["flight"]["state"] == "approved"
    # replay restarted at 16:00Z of the SAME day: the 17:30Z decision is in the future
    early = WorkerRuntime.from_settings(
        worker_settings("2026-06-18T16:00:00+00:00"), store=MemoryCycleStore()
    ).run_once()
    store.put(early)
    clock.t = early.written_at
    assert c.get(f"/api/flights/{fid}").json()["flight"]["state"] == "scheduled"
    # ... and the dispatcher can decide it afresh (the stale row is replaced, not a conflict)
    v = brief(c, fid)
    again = decide(c, fid, v, reason="second rehearsal")
    assert again.status_code == 200, again.text
    assert c.get(f"/api/flights/{fid}").json()["flight"]["state"] == "approved"
    assert len(repo.list_decisions()) == 2  # history is append-only


def test_another_sim_day_has_its_own_state(cycle: CycleResult) -> None:
    c, store, _, clock = api(cycle)
    flight, _ = yellow_flight_with_options(c)
    fid = flight["flight"]["id"]
    assert decide(c, fid, brief(c, fid), reason="fine").status_code == 200
    other = WorkerRuntime.from_settings(
        Settings(
            skycheck_role="worker",
            skycheck_source="replay",
            skycheck_replay_date="2026-11-26",
        ),
        store=MemoryCycleStore(),
    ).run_once()
    store.put(other)
    clock.t = other.written_at
    states = {f["flight"]["id"]: f["flight"]["state"] for f in c.get("/api/flights").json()}
    assert states and set(states.values()) == {"scheduled"}  # SIM ids repeat; decisions do not


def test_state_key_has_day_id_and_departure(cycle: CycleResult) -> None:
    f = cycle.flights[0].flight
    k = state_key(f)
    assert f.id in k and f"{f.departure_at:%H%M}" in k and k.startswith("2026-06-18:")
    moved = f.model_copy(update={"departure_at": f.departure_at + timedelta(minutes=5)})
    assert state_key(moved) != k


def test_restart_from_the_same_start_is_a_new_run_even_within_the_first_minutes() -> None:
    """Reviewer repro: a rehearsal decided right after the first cycle must not survive a
    restart from the same start_at (the new first cycle can be a few ms LATER than the old)."""
    first = WorkerRuntime.from_settings(worker_settings(), store=MemoryCycleStore()).run_once()
    c, store, repo, clock = api(first)
    flight, _ = yellow_flight_with_options(c)
    fid = flight["flight"]["id"]
    assert decide(c, fid, brief(c, fid), reason="rehearsal").status_code == 200
    assert c.get(f"/api/flights/{fid}").json()["flight"]["state"] == "approved"
    # the "restart": same start, the stored result is the rehearsal's (a few minutes on)
    store.put(first.model_copy(update={"valid_at": first.valid_at + timedelta(minutes=3)}))
    rt = WorkerRuntime.from_settings(worker_settings(), store=store, repo_factory=lambda: repo)
    again = rt.run_once()
    assert again.run_id and again.run_id != first.run_id
    clock.t = again.written_at
    assert c.get(f"/api/flights/{fid}").json()["flight"]["state"] == "scheduled"
    assert len(repo.list_decisions()) == 1  # decisions stay (append-only)


def test_cold_start_that_resumes_the_same_replay_keeps_its_run(tmp_path: Any) -> None:
    from skycheck.store.cycle_store import LocalCycleStore

    store = LocalCycleStore(tmp_path)
    store.save_replay(ReplayRequest(date="2026-06-18", speed=1.0))
    env = Settings(
        skycheck_role="worker", skycheck_source="replay", skycheck_replay_date="2026-06-18"
    )
    a = WorkerRuntime.from_settings(env, store=store).run_once()
    b = WorkerRuntime.from_settings(env, store=store).run_once()
    assert b.run_id == a.run_id  # same clock continuing: same run


# --- 4. re-verification and the PDF
def test_alternative_that_turned_non_green_is_409_alternative_changed(cycle: CycleResult) -> None:
    c, store, repo, _ = api(cycle)
    flight, alt = yellow_flight_with_options(c)
    fid = flight["flight"]["id"]
    opt = alt["options"][0]
    view = brief(c, fid)
    reddened = cycle.model_copy(
        update={
            "horizons": [
                h.model_copy(
                    update={
                        "statuses": [
                            s.model_copy(update={"color": "red", "weather_color": "red"})
                            for s in h.statuses
                        ]
                    }
                )
                for h in cycle.horizons
            ]
        }
    )
    store.put(reddened)  # same cycle id: only the evaluation moved
    r = decide(
        c,
        fid,
        view,
        alternative={"departure_at": opt["departure_at"], "destination": opt["destination"]},
    )
    assert r.status_code == 409 and r.json()["detail"]["reason"] == "alternative_changed"
    assert repo.list_decisions() == []


def test_tampered_decision_row_renders_a_mismatch_page_not_a_500(cycle: CycleResult) -> None:
    c, _, repo, _ = api(cycle)
    flight, _ = yellow_flight_with_options(c)
    fid = flight["flight"]["id"]
    d = decide(c, fid, brief(c, fid), reason="fine").json()
    with repo.session() as s, s.begin():
        row = s.get(DecisionRow, d["id"])
        assert row is not None
        snap = dict(row.snapshot)
        snap["cycle_id"] = "TAMPERED"
        s.execute(sa.update(DecisionRow).where(DecisionRow.id == d["id"]).values(snapshot=snap))
    r = c.get(f"/api/flights/{fid}/report.pdf", params={"decision_id": d["id"]})
    assert r.status_code == 200 and r.content.startswith(b"%PDF")
    assert b"Recomputed hash matches: NO - MISMATCH" in r.content


def test_report_is_always_one_page(cycle: CycleResult) -> None:
    c, _, repo, _ = api(cycle)
    flight, _ = yellow_flight_with_options(c)
    fid = flight["flight"]["id"]
    decide(c, fid, brief(c, fid), reason="x" * 600)
    dec = repo.list_decisions()[0]
    snap = dec.snapshot
    many = snap.model_copy(
        update={
            "facts": [
                snap.facts[0].model_copy(update={"id": f"F-X-{i}", "text": "long text " * 60})
                for i in range(80)
            ],
            "statuses": snap.statuses * 10,
            "briefing": None,
        }
    )
    big = dec.model_copy(update={"snapshot": many})
    pdf = render_report(big, cycle.written_at)
    assert len(re.findall(rb"/Type /Page\b(?!s)", pdf)) == 1
    assert b"more facts" in pdf and b"Recomputed hash matches" in pdf


def test_report_cites_stored_fact_ids_when_source_rows_are_omitted(cycle: CycleResult) -> None:
    c, _, repo, _ = api(cycle)
    flight, _ = yellow_flight_with_options(c)
    fid = flight["flight"]["id"]
    decide(c, fid, brief(c, fid), reason="reviewed")
    decision = repo.list_decisions()[0]
    snap = decision.snapshot
    briefing = snap.briefing
    assert briefing is not None
    facts = [snap.facts[0].model_copy(update={"id": f"F-REFERENCE-{i:02}"}) for i in range(14)]
    sentence = briefing.sentences[0].model_copy(update={"fact_ids": [f.id for f in facts]})
    snap = snap.model_copy(
        update={"facts": facts, "briefing": briefing.model_copy(update={"sentences": [sentence]})}
    )
    pdf = render_report(
        decision.model_copy(update={"snapshot": snap, "snapshot_sha256": sha256_of(snap)}),
        cycle.written_at,
    )
    assert b"[1, 2, 3, 4, 5]" in pdf
    for index in range(1, 6):
        assert f"[{index}] {facts[index - 1].id}".encode() in pdf
    assert b"Stored fact IDs: F-REFERENCE-05" in pdf
    assert b"F-REFERENCE-13" in pdf
    assert b"more facts in the stored snapshot" in pdf


# --- 5. request economy
def test_replay_pings_the_worker_only_when_the_selection_changed(cycle: CycleResult) -> None:
    pings: list[int] = []
    store = MemoryCycleStore()
    store.put(cycle)
    app = create_app(
        API_SETTINGS,
        FixedClock(cycle.written_at),
        store,
        repo=Repository(make_engine(API_SETTINGS)),
        worker_ping=lambda: bool(pings.append(1)) or True,
    )
    c = TestClient(app)
    body = {"date": "2026-06-18", "speed": 1}
    assert c.post("/api/replay", json=body).status_code == 200
    assert c.post("/api/replay", json=body).status_code == 200
    assert pings == [1]
    assert c.post("/api/replay", json={"date": "2026-11-26", "speed": 1}).status_code == 200
    assert pings == [1, 1]
    assert store.replay == ReplayRequest(date="2026-11-26", speed=1.0)


def test_live_cycle_within_a_minute_is_skipped() -> None:
    wall = FixedClock(datetime(2026, 6, 18, 17, 30, tzinfo=UTC))
    store = MemoryCycleStore()
    fixtures = REPO_ROOT / "data" / "fixtures" / "recordings"
    rt = WorkerRuntime.from_settings(
        Settings(skycheck_role="worker", skycheck_source="live"),
        FixedClock(datetime(2026, 11, 26, 8, 0, tzinfo=UTC)),
        ReplaySource(fixtures),
        store,
        wall,
    )
    first = rt.run_once()
    wall.advance(seconds=30)
    assert rt.run_once() is first and len(store.items) == 1  # skipped: nothing new stored
    wall.advance(seconds=31)
    assert rt.run_once() is not first and len(store.items) == 2


# ------------------------------------------------------------ alerts for approved alternatives
def test_alternative_weather_change_alert_only_for_a_worse_segment_not_yet_flown() -> None:
    now = datetime(2026, 6, 18, 19, 40, tzinfo=UTC)
    timings = [
        FlightSegmentTiming(
            segment_id="A-B",
            enter_at=now - timedelta(minutes=20),
            exit_at=now - timedelta(minutes=5),
        ),
        FlightSegmentTiming(
            segment_id="B-C",
            enter_at=now - timedelta(minutes=5),
            exit_at=now + timedelta(minutes=10),
        ),
    ]
    out = alternative_weather_change(
        "SIM-121",
        timings,
        {"A-B": "green", "B-C": "green"},
        {"A-B": "red", "B-C": "yellow"},
        now,
        "20260618T194000Z",
    )
    assert [a.segment_id for a in out] == ["B-C"]  # A-B already flown
    assert (
        out[0].kind == "weather_change" and out[0].sim and "approved alternative" in out[0].message
    )
    same = alternative_weather_change(
        "SIM-121", timings, {"B-C": "yellow"}, {"B-C": "yellow"}, now, "c"
    )
    assert same == []


# --- hashing stays backward compatible
def test_pre_alternative_snapshot_still_verifies(cycle: CycleResult) -> None:
    """A snapshot stored before `alternative` / `approved_alternative` existed re-hashes to the
    digest stored with its decision (shape: neither key present)."""
    from skycheck.contracts import DecisionSnapshot
    from skycheck.hashing import canonical_json, sha256_hex

    c, _, repo, _ = api(cycle)
    flight, _ = yellow_flight_with_options(c)
    fid = flight["flight"]["id"]
    d = decide(c, fid, brief(c, fid), reason="fine").json()
    snap = repo.list_decisions()[0].snapshot
    old = snap.model_dump(mode="json")
    old.pop("alternative")
    old["flight"].pop("approved_alternative")
    old_digest = sha256_hex(
        __import__("json").dumps(old, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    )
    assert old_digest == sha256_of(DecisionSnapshot.model_validate(old)) == d["snapshot_sha256"]
    assert '"alternative"' not in canonical_json(snap)


# --- B2: the alternative is read from the verified snapshot
def _tamper_alternative_column(repo: Repository, decision_id: str) -> None:
    with repo.session() as s, s.begin():
        s.execute(
            sa.update(DecisionRow)
            .where(DecisionRow.id == decision_id)
            .values(alternative={"departure_at": "2026-06-18T23:00:00Z", "destination": "XXX"})
        )


def test_edited_alternative_column_is_not_trusted(cycle: CycleResult) -> None:
    c, _, repo, _ = api(cycle)
    fid, _, dec = approve_alternative(c)
    _tamper_alternative_column(repo, dec["id"])
    r = c.get("/api/flights")
    assert r.status_code == 503 and "integrity" in r.json()["detail"]
    pdf = c.get(f"/api/flights/{fid}/report.pdf", params={"decision_id": dec["id"]})
    assert pdf.status_code == 200
    assert b"NO - MISMATCH" in pdf.content and b"alternative edited" in pdf.content


# --- B3: the original plan is locked at its own departure
def _flight_with_later_option(c: TestClient) -> tuple[dict[str, Any], dict[str, Any]]:
    for f in c.get("/api/flights").json():
        fl = f["flight"]
        if fl["state"] != "scheduled":
            continue
        for o in c.post(f"/api/flights/{fl['id']}/alternatives", json={}).json()["options"]:
            if o["shift_min"] > 0:
                return fl, o
    raise AssertionError("no flight with a later alternative")


def test_after_the_original_departure_only_hold_remains_while_the_alternative_waits(
    cycle: CycleResult,
) -> None:
    c, _, repo, clock = api(cycle)
    fl, opt = _flight_with_later_option(c)
    fid = fl["id"]
    alt = {"departure_at": opt["departure_at"], "destination": opt["destination"]}
    assert decide(c, fid, brief(c, fid), alternative=alt).status_code == 200
    orig = datetime.fromisoformat(fl["departure_at"])
    clock.t = clock.t + (orig - cycle.valid_at) + timedelta(minutes=1)  # ORIGINAL has left
    v = brief(c, fid)
    assert v["allowed_actions"] == ["hold"]
    late = decide(c, fid, v, reason="late approve of the original plan")
    assert late.status_code == 409 and late.json()["detail"]["reason"] == "departure_passed"
    override = decide(
        c,
        fid,
        v,
        action="override_approve",
        reason="late",
        confirmed_by="Dana Lee",
        confirmed_by_role="supervisor",
    )
    assert override.status_code == 409
    held = decide(c, fid, v, action="hold", hold_reason_code="weather_at_eta")
    assert held.status_code == 200, held.text


# --- B4: a failed re-evaluation turns the COLOR red, never the state
def test_airborne_alternative_stays_airborne_and_red_when_its_evaluation_fails(
    cycle: CycleResult, monkeypatch: pytest.MonkeyPatch
) -> None:
    from skycheck.api.alternatives import AlternativeEvaluator

    c, _, _, clock = api(cycle)
    fid, opt, _ = approve_alternative(c)
    dep = datetime.fromisoformat(opt["departure_at"])
    clock.t = clock.t + (dep - cycle.valid_at) + timedelta(minutes=2)

    def boom(self: Any, candidate: Any) -> Any:
        raise RuntimeError("evaluation down")

    monkeypatch.setattr(AlternativeEvaluator, "with_segments", boom)
    fl = c.get(f"/api/flights/{fid}").json()["flight"]
    alt = fl["approved_alternative"]
    assert alt["status"] == "red" and alt["timings"], alt
    assert fl["state"] == "airborne" and fl["status"] == "red"
    assert set(alt["segment_colors"].values()) == {"red"}


# --- start-up refuses a database that is behind the code
def test_startup_refuses_a_database_at_an_older_revision(tmp_path: Any) -> None:
    from alembic.config import Config

    from alembic import command
    from skycheck.store.db import SchemaOutOfDate

    url = f"sqlite:///{tmp_path / 'old.db'}"
    cfg = Config(str(REPO_ROOT / "services" / "api" / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "services" / "api" / "alembic"))
    cfg.cmd_opts = type("O", (), {"x": [f"url={url}"]})()  # type: ignore[assignment]
    command.upgrade(cfg, "0002")
    with pytest.raises(SchemaOutOfDate, match="alembic upgrade head"):
        Repository(make_engine(Settings(database_url=url)))
    command.upgrade(cfg, "head")
    Repository(make_engine(Settings(database_url=url)))  # current: starts


# --- integrity notes
def test_decision_log_lists_a_tampered_row_with_integrity_ok_false(cycle: CycleResult) -> None:
    c, _, repo, _ = api(cycle)
    fid, _, dec = approve_alternative(c)
    assert c.get("/api/decisions").json()[0]["integrity_ok"] is True
    _tamper_alternative_column(repo, dec["id"])
    r = c.get("/api/decisions")
    assert r.status_code == 200
    row = next(d for d in r.json() if d["id"] == dec["id"])
    assert row["integrity_ok"] is False and row["flight_id"] == fid


def test_a_tampered_decision_does_not_blind_the_alert_job(
    cycle: CycleResult, caplog: pytest.LogCaptureFixture
) -> None:
    c, store, repo, _ = api(cycle)
    _, _, dec = approve_alternative(c)
    _tamper_alternative_column(repo, dec["id"])
    rt = WorkerRuntime.from_settings(worker_settings(), store=store, repo_factory=lambda: repo)
    stale = [f.model_copy(update={"stale": True, "ok": False}) for f in cycle.feeds[:1]]
    current = cycle.model_copy(update={"feeds": [*stale, *cycle.feeds[1:]]})
    with caplog.at_level("ERROR"):
        rt._publish_alerts(cycle, current)
    assert "failed its integrity check" in caplog.text
    kinds = {a.kind for a in repo.list_alerts()}
    assert "feed_stale" in kinds  # alerts for everything else still appear


# --- a stale env start without a stored selection: every cold start is a new run
def test_env_replay_start_without_a_stored_selection_makes_each_cold_start_a_new_run() -> None:
    store = MemoryCycleStore()
    env = worker_settings()  # SKYCHECK_REPLAY_START set in the environment
    a = WorkerRuntime.from_settings(env, store=store).run_once()
    store.put(a)
    b = WorkerRuntime.from_settings(env, store=store).run_once()  # a cold instance
    assert b.run_id != a.run_id  # decisions of the first run are gone: keep a stored selection
