"""Decisions, briefing view, roster and alerts: safety rules 6 and 7 enforced by the API."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool  # noqa: F401

from skycheck.alerts import compute_alerts
from skycheck.api.main import create_app
from skycheck.api.roster import Roster, edit_distance, same_person
from skycheck.clock import FixedClock
from skycheck.config import Settings
from skycheck.contracts import Color, Decision, DecisionRequest, Flight
from skycheck.hashing import sha256_of
from skycheck.store.cycle_store import MemoryCycleStore
from skycheck.store.db import make_engine
from skycheck.store.repo import DecisionConflict, Repository
from tests.decision_world import NOW, fake_writer, mk_flight, mk_result

SETTINGS = Settings(skycheck_role="api", database_url="sqlite:///:memory:")


def world(
    colors: dict[str, Color] | None = None, writer: Any = fake_writer
) -> tuple[TestClient, MemoryCycleStore, Repository, FixedClock]:
    store = MemoryCycleStore()
    store.put(mk_result(colors))
    repo = Repository(make_engine(SETTINGS))
    clock = FixedClock(NOW)
    app = create_app(SETTINGS, clock, store, repo=repo, briefing_writer=writer)
    return TestClient(app), store, repo, clock


def brief(c: TestClient) -> dict[str, Any]:
    r = c.get("/api/flights/SIM-1/briefing")
    assert r.status_code == 200, r.text
    return r.json()  # type: ignore[no-any-return]


def body(view: dict[str, Any], action: str, user: str = "Ana Ruiz", **kw: Any) -> dict[str, Any]:
    role = "supervisor" if user in ("Dana Lee", "Sam Patel") else "dispatcher"
    return {
        "action": action,
        "user": user,
        "role": role,
        "shown_snapshot_sha256": view["snapshot_sha256"],
        **kw,
    }


def post(c: TestClient, view: dict[str, Any], action: str, **kw: Any) -> Any:
    return c.post("/api/flights/SIM-1/decisions", json=body(view, action, **kw))


YELLOW: dict[str, Color] = {"LAL-TPA": "yellow", "LAL-STX": "green"}
RED: dict[str, Color] = {"LAL-TPA": "red", "LAL-STX": "green"}


# ------------------------------------------------------------ roster
def test_roster_endpoint() -> None:
    c, *_ = world()
    users = c.get("/api/roster").json()
    assert {"name": "Dana Lee", "role": "supervisor"} in users
    assert {u["role"] for u in users} == {"dispatcher", "supervisor"}


def test_name_matching() -> None:
    assert edit_distance("kitten", "sitting") == 3
    assert same_person("Ana Ruiz", "  ana   RUIZ ")
    assert same_person("Ana Ruiz", "Ana Ruiz Jr")  # prefix
    assert same_person("Ana Ruiz", "Ana Ruis")  # 1 edit
    assert not same_person("Ana Ruiz", "Dana Lee")
    assert Roster().lookup("dana  lee") is not None
    assert Roster().lookup("Dana") is None


# ------------------------------------------------------------ briefing view
def test_briefing_view_green_yellow_red() -> None:
    for colors, actions, needs in (
        (None, ["approve", "hold"], False),
        (YELLOW, ["approve", "hold"], True),
        (RED, ["hold", "override_approve"], False),
    ):
        c, _, repo, _ = world(colors)
        v = brief(c)
        assert v["allowed_actions"] == actions and v["approve_needs_reason"] is needs
        assert v["snapshot_sha256"] == sha256_of(repo.get_snapshot(v["snapshot_sha256"], "SIM-1"))
        assert v["snapshot"]["briefing"]["fallback"] is False


def test_briefing_failure_falls_back_to_fact_list() -> None:
    def boom(*a: Any, **k: Any) -> Any:
        raise RuntimeError("llm down")

    c, *_ = world(writer=boom)
    v = brief(c)
    b = v["snapshot"]["briefing"]
    assert b["fallback"] is True and b["sentences"] == [] and b["model"] == "none"
    assert b["facts"] == v["snapshot"]["facts"] and b["facts"]


def test_unknown_flight_404() -> None:
    c, *_ = world()
    assert c.get("/api/flights/NOPE/briefing").status_code == 404


def test_flight_detail_facts_resolve_hits() -> None:
    c, *_ = world(RED)
    d = c.get("/api/flights/SIM-1").json()
    cited = {i for s in d["statuses_at_eta"] for h in s["hits"] for i in h["fact_ids"]}
    assert {f["id"] for f in d["facts"]} == cited


# ------------------------------------------------------------ happy paths
def test_green_approve_stores_snapshot_and_hash() -> None:
    c, _, repo, _ = world()
    v = brief(c)
    r = post(c, v, "approve")
    assert r.status_code == 200, r.text
    dec = r.json()
    assert (
        dec["snapshot_sha256"]
        == v["snapshot_sha256"]
        == sha256_of(repo.list_decisions()[0].snapshot)
    )
    assert dec["snapshot"] == v["snapshot"]
    assert c.get("/api/flights/SIM-1").json()["flight"]["state"] == "approved"
    assert [d["id"] for d in c.get("/api/decisions").json()] == [dec["id"]]


def test_yellow_approve_with_reason_and_hold_with_code() -> None:
    c, _, _, clock = world(YELLOW)
    v = brief(c)
    assert (
        post(c, v, "approve", reason="  crew accepts  ").json()["request"]["reason"]
        == "crew accepts"
    )
    clock.advance(seconds=1)
    v = brief(c)
    r = post(c, v, "hold", hold_reason_code="weather_at_eta")
    assert r.status_code == 200
    assert c.get("/api/flights/SIM-1").json()["flight"]["state"] == "held"
    newest = c.get("/api/decisions").json()
    assert [d["request"]["action"] for d in newest] == ["hold", "approve"]


def test_red_override_with_supervisor() -> None:
    c, *_ = world(RED)
    v = brief(c)
    r = post(
        c,
        v,
        "override_approve",
        reason="medevac",
        confirmed_by="dana lee",
        confirmed_by_role="supervisor",
    )
    assert r.status_code == 200, r.text
    req = r.json()["request"]
    assert req["confirmed_by"] == "Dana Lee" and req["confirmed_by_role"] == "supervisor"


def test_hold_on_red_allowed() -> None:
    c, *_ = world(RED)
    assert post(c, brief(c), "hold", hold_reason_code="no_data").status_code == 200


# ------------------------------------------------------------ rejections
def test_yellow_approve_needs_typed_reason() -> None:
    c, *_ = world(YELLOW)
    v = brief(c)
    assert post(c, v, "approve").status_code == 422
    assert post(c, v, "approve", reason="   ").status_code == 422


def test_plain_approve_on_red_rejected() -> None:
    c, _, repo, _ = world(RED)
    r = post(c, brief(c), "approve", reason="please")
    assert r.status_code == 409 and r.json()["detail"]["reason"] == "action_not_allowed"
    assert repo.list_decisions() == []


def test_override_only_on_red() -> None:
    for colors in (None, YELLOW):
        c, *_ = world(colors)
        r = post(
            c,
            brief(c),
            "override_approve",
            reason="x",
            confirmed_by="Dana Lee",
            confirmed_by_role="supervisor",
        )
        assert r.status_code == 409


@pytest.mark.parametrize(
    ("confirmed_by", "code"),
    [
        ("Ben Carter", 403),  # a dispatcher claiming supervisor
        ("Nobody Here", 422),  # unknown
        ("Ana Ruiz", 422),  # self: the contract rejects it before the server
        ("ana  ruiz", 403),
    ],
)
def test_override_confirmer_rejected(confirmed_by: str, code: int) -> None:
    c, _, repo, _ = world(RED)
    r = post(
        c,
        brief(c),
        "override_approve",
        reason="x",
        confirmed_by=confirmed_by,
        confirmed_by_role="supervisor",
    )
    assert r.status_code == code, r.text
    assert repo.list_decisions() == []


def test_supervisor_cannot_confirm_themselves_or_near_duplicate() -> None:
    c, *_ = world(RED)
    v = brief(c)
    for name in ("Dana Lee", "dana lee ", "Dana Lea"):
        r = post(
            c,
            v,
            "override_approve",
            user="Dana Lee",
            reason="x",
            confirmed_by=name,
            confirmed_by_role="supervisor",
        )
        assert r.status_code == 422, (name, r.text)
    ok = post(
        c,
        v,
        "override_approve",
        user="Dana Lee",
        reason="x",
        confirmed_by="Sam Patel",
        confirmed_by_role="supervisor",
    )
    assert ok.status_code == 200


def test_unknown_user_and_role_mismatch() -> None:
    c, *_ = world()
    v = brief(c)
    r = c.post("/api/flights/SIM-1/decisions", json={**body(v, "approve"), "user": "Mallory"})
    assert r.status_code == 403
    r = c.post("/api/flights/SIM-1/decisions", json={**body(v, "approve"), "role": "supervisor"})
    assert r.status_code == 403


def test_unknown_snapshot_409() -> None:
    c, *_ = world()
    v = brief(c)
    r = post(c, {**v, "snapshot_sha256": "0" * 64}, "approve")
    assert r.status_code == 409 and r.json()["detail"]["reason"] == "unknown_snapshot"


def test_snapshot_of_another_flight_409() -> None:
    store = MemoryCycleStore()
    res = mk_result(
        flights=[
            mk_flight({"LAL-TPA": "green"}),
            mk_flight({"LAL-STX": "green"}, flight_id="SIM-2"),
        ]
    )
    store.put(res)
    repo = Repository(make_engine(SETTINGS))
    c = TestClient(
        create_app(SETTINGS, FixedClock(NOW), store, repo=repo, briefing_writer=fake_writer)
    )
    v2 = c.get("/api/flights/SIM-2/briefing").json()
    r = c.post("/api/flights/SIM-1/decisions", json=body(v2, "approve"))
    assert r.status_code == 409


def test_color_changed_between_briefing_and_decision_409() -> None:
    c, store, repo, _ = world()
    v = brief(c)
    store.put(mk_result(RED))  # the next cycle turned it red
    r = post(c, v, "approve")
    assert r.status_code == 409
    assert r.json()["detail"] == {"reason": "color_changed", "current": "red", "shown": "green"}
    assert repo.list_decisions() == []


def test_stale_worker_turns_red_and_blocks_green_snapshot() -> None:
    c, _, repo, clock = world()
    v = brief(c)
    clock.advance(hours=3)  # the worker died: re-aged result is red NO_DATA
    r = post(c, v, "approve")
    assert r.status_code == 409 and r.json()["detail"]["current"] == "red"
    assert repo.list_decisions() == []


def test_hold_requires_reason_code_422() -> None:
    c, *_ = world()
    assert post(c, brief(c), "hold").status_code == 422


def test_decisions_are_append_only() -> None:
    c, _, repo, _ = world()
    post(c, brief(c), "approve")
    from skycheck.store.db import DecisionRow

    with repo.session() as s, pytest.raises(RuntimeError, match="append-only"):
        row = s.query(DecisionRow).one()
        row.reason = "edited"
        s.commit()


# ------------------------------------------------------------ alerts
def test_hold_cleared_once_and_seen_idempotent() -> None:
    c, _, repo, _ = world(RED)
    assert post(c, brief(c), "hold", hold_reason_code="weather_at_eta").status_code == 200
    sim1 = Flight.model_validate(c.get("/api/flights/SIM-1").json()["flight"])
    held = repo.held_flights([sim1], NOW)
    assert list(held) == ["SIM-1"]
    still_red = mk_result(RED)
    assert compute_alerts(still_red, still_red, held, {}) == []
    green = mk_result()
    created = repo.add_alerts(compute_alerts(still_red, green, held, {}))
    assert [a.kind for a in created] == ["hold_cleared"] and created[0].sim
    assert repo.add_alerts(compute_alerts(still_red, mk_result(), held, {})) == []
    alerts = c.get("/api/alerts").json()
    assert len(alerts) == 1
    aid = alerts[0]["id"]
    assert c.get("/api/flights/SIM-1").json()["flight"]["state"] == "held"  # human decides
    s1 = c.post(f"/api/alerts/{aid}/seen", json={"user": "Ben Carter", "role": "dispatcher"})
    s2 = c.post(f"/api/alerts/{aid}/seen", json={"user": "Ana Ruiz", "role": "dispatcher"})
    assert s1.json()["seen_by"] == s2.json()["seen_by"] == "Ben Carter"
    assert (
        c.post(f"/api/alerts/{aid}/seen", json={"user": "Eve", "role": "dispatcher"}).status_code
        == 403
    )
    assert (
        c.post("/api/alerts/nope/seen", json={"user": "Ana Ruiz", "role": "dispatcher"}).status_code
        == 404
    )


def test_weather_change_only_for_remaining_segments_of_airborne_flights() -> None:
    before = mk_result(
        flights=[mk_flight({"LAL-TPA": "green", "LAL-STX": "green"}, departs_in_min=-5)]
    )
    after = mk_result(
        at=NOW,
        flights=[mk_flight({"LAL-TPA": "red", "LAL-STX": "yellow"}, departs_in_min=-5)],
    )
    approved = {"SIM-1": "approved"}
    alerts = compute_alerts(before, after, {}, approved)
    # LAL-TPA exits at departure+10 min = NOW+5 (remaining); LAL-STX exits NOW+15 (remaining)
    assert {a.segment_id for a in alerts if a.kind == "weather_change"} == {"LAL-TPA", "LAL-STX"}
    known = {f.id for f in after.facts}
    assert all(set(a.fact_ids) <= known and a.fact_ids for a in alerts)
    # a segment already flown does not alert
    late = mk_result(
        at=NOW.replace(minute=45),
        flights=[
            mk_flight(
                {"LAL-TPA": "red", "LAL-STX": "red"}, departs_in_min=-20, now=NOW.replace(minute=45)
            )
        ],
    )
    kinds = {(a.segment_id) for a in compute_alerts(before, late, {}, approved)}
    assert "LAL-TPA" not in kinds  # exit_at (NOW+5min... in the past at 17:45)
    # scheduled flights never raise weather_change
    sched = mk_result(RED)
    assert compute_alerts(mk_result(), sched, {}, approved) == []
    # improvement does not alert
    assert compute_alerts(after, before, {}, approved) == []


def test_feed_stale_alert_once_per_transition() -> None:
    ok = mk_result()
    stale = mk_result(stale_feeds=("traffic",))
    a = compute_alerts(ok, stale, {}, {})
    assert [x.kind for x in a] == ["feed_stale"] and not a[0].sim
    assert compute_alerts(stale, stale, {}, {}) == []


def test_alerts_listing_unseen_first_newest_first() -> None:
    c, _, repo, _ = world()
    from datetime import timedelta

    from skycheck.contracts import Alert

    def mk(i: str, mins: int) -> Alert:
        return Alert(
            id=i, kind="feed_stale", message=i, created_at=NOW + timedelta(minutes=mins), sim=False
        )

    repo.add_alerts([mk("a", 1), mk("b", 2), mk("c", 3)])
    c.post("/api/alerts/c/seen", json={"user": "Ana Ruiz", "role": "dispatcher"})
    assert [a["id"] for a in c.get("/api/alerts").json()] == ["b", "a", "c"]


# ------------------------------------------------------------ store
def test_briefing_cache_roundtrip() -> None:
    from skycheck.llm.gemini import CacheEntry

    repo = Repository(make_engine(SETTINGS))
    cache = repo.response_cache(lambda: NOW)
    assert cache.get("k") is None
    e = CacheEntry(schema_name="S", model="m", prompt_version="v1", raw_text="{}")
    cache.put("k", e)
    cache.put("k", e)  # idempotent
    assert cache.get("k") == e


def test_alembic_matches_models(tmp_path: Any) -> None:
    import sqlalchemy as sa
    from alembic.config import Config

    from alembic import command
    from skycheck.config import REPO_ROOT
    from skycheck.store.db import Base

    url = f"sqlite:///{tmp_path / 'm.db'}"
    cfg = Config(str(REPO_ROOT / "services" / "api" / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "services" / "api" / "alembic"))
    cfg.cmd_opts = type("O", (), {"x": [f"url={url}"]})()  # type: ignore[assignment]
    command.upgrade(cfg, "head")
    insp = sa.inspect(sa.create_engine(url))
    assert set(Base.metadata.tables) <= set(insp.get_table_names())
    for name, table in Base.metadata.tables.items():
        assert {c.name for c in table.columns} == {c["name"] for c in insp.get_columns(name)}


# ------------------------------------------------------------ M4 review fixes
def reason_of(r: Any) -> str:
    return str(r.json()["detail"]["reason"])


def state_of(c: TestClient) -> str:
    return str(c.get("/api/flights/SIM-1").json()["flight"]["state"])


def test_undecided_flight_past_departure_cannot_be_decided_and_is_not_airborne() -> None:
    c, _, repo, clock = world(RED)
    v = brief(c)
    clock.advance(minutes=35)  # departure was NOW+30
    assert state_of(c) == "scheduled"  # never implicitly dispatched
    late = brief(c)
    assert late["allowed_actions"] == []
    for action, kw in (("hold", {"hold_reason_code": "other"}), ("approve", {})):
        r = post(c, v, action, **kw)
        assert r.status_code == 409 and reason_of(r) == "departure_passed", r.text
    assert repo.list_decisions() == []


def test_held_flight_past_departure_stays_held_and_cannot_be_decided() -> None:
    c, _, repo, clock = world()
    v = brief(c)
    assert post(c, v, "hold", hold_reason_code="weather_at_eta").status_code == 200
    v2 = brief(c)
    clock.advance(minutes=35)
    assert state_of(c) == "held"
    assert brief(c)["allowed_actions"] == []
    r = post(c, v2, "approve")
    assert r.status_code == 409 and reason_of(r) == "departure_passed"
    assert len(repo.list_decisions()) == 1


def test_approved_flight_past_departure_flies_but_cannot_be_decided() -> None:
    c, _, repo, clock = world()
    assert post(c, brief(c), "approve").status_code == 200
    v2 = brief(c)
    assert state_of(c) == "approved"
    clock.advance(minutes=35)
    assert state_of(c) == "airborne"
    assert brief(c)["allowed_actions"] == []
    r = post(c, v2, "hold", hold_reason_code="other")
    assert r.status_code == 409 and reason_of(r) == "departure_passed"
    clock.advance(minutes=60)
    assert state_of(c) == "landed"
    assert len(repo.list_decisions()) == 1


def test_weather_change_only_for_approved_airborne_flights() -> None:
    before = mk_result(
        flights=[mk_flight({"LAL-TPA": "green", "LAL-STX": "green"}, departs_in_min=-5)]
    )
    after = mk_result(
        flights=[mk_flight({"LAL-TPA": "red", "LAL-STX": "yellow"}, departs_in_min=-5)]
    )
    assert compute_alerts(before, after, {}, {}) == []  # undecided: nobody dispatched it
    assert compute_alerts(before, after, {"SIM-1": "d1"}, {"SIM-1": "held"}) == []
    got = compute_alerts(before, after, {}, {"SIM-1": "approved"})
    assert {a.kind for a in got} == {"weather_change"}


def test_alternative_the_server_does_not_suggest_is_rejected() -> None:
    c, _, repo, _ = world()
    alt = {"departure_at": "2026-06-18T18:30:00Z", "destination": "TPA"}
    r = post(c, brief(c), "approve", alternative=alt)
    assert r.status_code == 422 and "not one of the options" in r.json()["detail"]
    assert repo.list_decisions() == []


def test_stale_snapshot_after_a_newer_cycle_409() -> None:
    c, store, repo, clock = world()
    v = brief(c)
    clock.advance(minutes=1)
    store.put(mk_result(at=NOW.replace(minute=31)))  # a new cycle, same colors
    r = post(c, v, "approve")
    assert r.status_code == 409 and reason_of(r) == "stale_snapshot"
    assert repo.list_decisions() == []
    assert post(c, brief(c), "approve").status_code == 200  # refetched: fine


def test_one_snapshot_decides_once() -> None:
    c, _, repo, _ = world()
    v = brief(c)
    assert post(c, v, "hold", hold_reason_code="weather_at_eta").status_code == 200
    r = post(c, v, "approve")  # same snapshot, the flight was decided since
    assert r.status_code == 409 and reason_of(r) == "decided_since"
    r = post(c, v, "hold", hold_reason_code="weather_at_eta")
    assert r.status_code == 409 and reason_of(r) == "decided_since"
    assert len(repo.list_decisions()) == 1
    v2 = brief(c)  # looking again lets the dispatcher decide again
    assert post(c, v2, "approve").status_code == 200
    assert post(c, v2, "approve").status_code == 409


def make_decision(c: TestClient, repo: Repository, did: str) -> Decision:
    v = brief(c)
    snap = repo.get_snapshot(v["snapshot_sha256"], "SIM-1")
    assert snap is not None
    req = DecisionRequest.model_validate(
        {
            "action": "hold",
            "hold_reason_code": "other",
            "user": "Ana Ruiz",
            "role": "dispatcher",
            "shown_snapshot_sha256": v["snapshot_sha256"],
        }
    )
    return Decision(
        id=did,
        flight_id="SIM-1",
        request=req,
        created_at=NOW,
        snapshot=snap,
        snapshot_sha256=v["snapshot_sha256"],
    )


def states(repo: Repository, d: Decision) -> dict[str, str]:
    got = repo.flight_states([d.snapshot.flight], d.snapshot.valid_at)
    return {k: v.state for k, v in got.items()}


def test_compare_and_set_lets_only_one_of_two_decisions_commit() -> None:
    c, _, repo, _ = world()
    first, second = make_decision(c, repo, "D-1"), make_decision(c, repo, "D-2")
    cid = first.snapshot.cycle_id
    repo.add_decision(
        first, "held", seen_decision_id="", snapshot_cycle_id=cid, latest_cycle_id=lambda: cid
    )
    with pytest.raises(DecisionConflict) as e:  # both read "no decision yet"
        repo.add_decision(
            second, "held", seen_decision_id="", snapshot_cycle_id=cid, latest_cycle_id=lambda: cid
        )
    assert e.value.reason == "decided_since"
    with pytest.raises(DecisionConflict) as e2:  # saw D-1, but D-1 is no longer... a stale id
        repo.add_decision(
            second,
            "held",
            seen_decision_id="D-0",
            snapshot_cycle_id=cid,
            latest_cycle_id=lambda: cid,
        )
    assert e2.value.reason == "decided_since"
    assert [d.id for d in repo.list_decisions()] == ["D-1"]
    assert states(repo, first) == {"SIM-1": "held"}
    repo.add_decision(
        second,
        "approved",
        seen_decision_id="D-1",
        snapshot_cycle_id=cid,
        latest_cycle_id=lambda: cid,
    )
    assert states(repo, first) == {"SIM-1": "approved"}


def test_cycle_moving_before_commit_rolls_everything_back() -> None:
    c, _, repo, _ = world()
    d = make_decision(c, repo, "D-1")
    with pytest.raises(DecisionConflict) as e:
        repo.add_decision(
            d, "held", seen_decision_id="", snapshot_cycle_id="old", latest_cycle_id=lambda: "new"
        )
    assert e.value.reason == "stale_snapshot"
    assert repo.list_decisions() == [] and states(repo, d) == {}


def test_served_snapshots_older_than_24h_are_pruned() -> None:
    from datetime import timedelta

    c, _, repo, _ = world()
    v = brief(c)
    snap = repo.get_snapshot(v["snapshot_sha256"], "SIM-1")
    assert snap is not None and repo.snapshot_count() == 1
    repo.put_snapshot("a" * 64, snap, NOW + timedelta(hours=23))
    assert repo.snapshot_count() == 2  # the first is 23 h old: kept
    repo.put_snapshot("b" * 64, snap, NOW + timedelta(hours=25))
    assert repo.snapshot_count() == 2  # the one from NOW is 25 h old: pruned; a (2 h) and b stay
    assert repo.get_snapshot(v["snapshot_sha256"], "SIM-1") is None


def test_sqlite_refused_on_cloud_run() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="SQLite on Cloud Run"):
        Settings(k_service="skycheck-api", database_url="sqlite:///./x.db")
    Settings(k_service="skycheck-api", database_url="postgresql+pg8000://u:p@h/db")
    Settings(k_service="skycheck-api", database_url="sqlite:///./x.db", allow_ephemeral_db=True)
    Settings(database_url="sqlite:///./x.db")  # local dev: no K_SERVICE


def test_postgres_append_only_trigger_is_postgres_only() -> None:
    from types import SimpleNamespace

    from skycheck.store.db import POSTGRES_APPEND_ONLY_SQL, install_append_only

    ran: list[str] = []
    conn = SimpleNamespace(
        dialect=SimpleNamespace(name="sqlite"), exec_driver_sql=lambda q: ran.append(q)
    )
    assert install_append_only(conn) is False and ran == []  # type: ignore[arg-type]
    conn.dialect.name = "postgresql"
    assert install_append_only(conn) is True  # type: ignore[arg-type]
    joined = " ".join(ran)
    assert ran == list(POSTGRES_APPEND_ONLY_SQL)
    assert "BEFORE UPDATE OR DELETE ON decisions" in joined and "BEFORE TRUNCATE" in joined
