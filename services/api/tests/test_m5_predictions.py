"""M5: the weather model in the cycle (ADR 0007), horizons, ?at=, ETA leads, re-aging."""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from skycheck.clock import FixedClock
from skycheck.config import REPO_ROOT
from skycheck.contracts import CycleResult, SegmentStatus
from skycheck.core import rules
from skycheck.cycle import (
    HORIZON_OFFSETS_MIN,
    OBS_OR_PREDICTION_RULE_IDS,
    is_pipeline_error,
    reage_result,
    run_cycle,
    status_at_eta,
)
from skycheck.forecast import Forecaster, history_from_metars
from skycheck.ingest.sources import ReplaySource
from skycheck.store.cycle_store import MemoryCycleStore
from tests.core.conftest import inputs
from tests.test_api_routes import NOW as API_NOW
from tests.test_api_routes import api
from tests.test_cycle import NOW, SEGMENTS, STATIONS, FakeSource, metar

DATA = REPO_ROOT / "data"
DEMO = DATA / "fixtures" / "demo-day" / "recordings"
Fn = Callable[[float], float]


class FakeModel:
    """Stands in for the XGBoost model: p is a function of the lead; records every lead asked."""

    source = "SkyCheck weather model v1"

    def __init__(self, fn: Fn) -> None:
        self.fn = fn
        self.calls: list[float] = []

    def predict_segment(self, history: Any, stations: Any, issue_time: Any, lead_min: float) -> Any:
        self.calls.append(lead_min)
        return SimpleNamespace(
            p_below_limits=self.fn(lead_min),
            cause="thunderstorm",
            worst_station=stations[0],
            model_version="v1",
        )


def patch_model(monkeypatch: pytest.MonkeyPatch, model: Any) -> None:
    monkeypatch.setattr("skycheck.cycle.load_weather_model", lambda path: model)


FLIGHT_NOW = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)  # the SIM day's first flight leaves 12:05


def cycle(now: datetime = NOW) -> CycleResult:
    src = FakeSource([])
    src.metar_records = [metar(s, at=now) for s in STATIONS]
    return run_cycle(src, FixedClock(now), SEGMENTS, data_dir=DATA)


def all_statuses(res: CycleResult) -> list[SegmentStatus]:
    return [
        *res.statuses,
        *(s for h in res.horizons for s in h.statuses),
        *(s for d in res.flights for s in d.statuses_at_eta),
    ]


def rule_ids(st: SegmentStatus) -> set[str]:
    return {h.rule_id for h in st.hits}


# ------------------------------------------------------------------ failures are NO_PREDICTION
def boom(lead: float) -> float:
    raise RuntimeError("inference failed")


@pytest.mark.parametrize("model", [None, FakeModel(boom), FakeModel(lambda lead: float("nan"))])
def test_model_failure_is_no_prediction_and_never_green(
    monkeypatch: pytest.MonkeyPatch, model: Any
) -> None:
    patch_model(monkeypatch, model)
    res = cycle()
    sts = all_statuses(res)
    assert sts and len(res.horizons) == 3
    for st in sts:
        assert st.p_below_limits is None and "NO_PREDICTION" in rule_ids(st)
        assert st.color != "green"


def test_lead_beyond_three_hours_is_no_prediction(monkeypatch: pytest.MonkeyPatch) -> None:
    patch_model(monkeypatch, FakeModel(lambda lead: 0.01))
    res = cycle()
    late = [
        s
        for d in res.flights
        for s, t in zip(d.statuses_at_eta, d.flight.timings, strict=True)
        if t.enter_at - NOW > timedelta(minutes=180)
    ]
    assert late, "the SIM day has flights entering segments more than 3 h out"
    assert all(s.p_below_limits is None and s.color != "green" for s in late)


def test_forecaster_unknown_segment_or_missing_model_gives_none() -> None:
    f = Forecaster(None, [], NOW, SEGMENTS)
    assert f("LAL-TPA", NOW).p_below_limits is None
    g = Forecaster(FakeModel(lambda lead: 0.2), [], NOW, SEGMENTS)  # type: ignore[arg-type]
    assert g("NOPE-XXX", NOW).p_below_limits is None  # unknown segment: no prediction
    assert g("LAL-TPA", NOW).p_below_limits == 0.2
    assert g("LAL-TPA", NOW + timedelta(minutes=181)).p_below_limits is None
    assert g("LAL-TPA", NOW - timedelta(hours=1)).p_below_limits == 0.2  # past counts as now


# ------------------------------------------------------------------ colors at horizons
def test_horizons_present_and_thresholds(monkeypatch: pytest.MonkeyPatch) -> None:
    by_lead = {0: 0.05, 60: 0.35, 120: 0.65, 180: 0.1}
    patch_model(monkeypatch, FakeModel(lambda lead: by_lead[round(lead)]))
    res = cycle()
    assert [h.offset_min for h in res.horizons] == list(HORIZON_OFFSETS_MIN) == [60, 120, 180]
    seg_ids = {s.segment_id for s in res.segments}
    for h in res.horizons:
        assert h.valid_at == NOW + timedelta(minutes=h.offset_min)
        assert {s.segment_id for s in h.statuses} == seg_ids
        assert all(s.valid_at == h.valid_at for s in h.statuses)
    h60, h120, h180 = (h.statuses for h in res.horizons)
    assert all(s.p_below_limits == 0.35 and "P_BELOW_GT_30" in rule_ids(s) for s in h60)
    assert all(s.color in ("yellow", "red") for s in h60)  # > 30 % is yellow at least
    assert all(s.p_below_limits == 0.65 and "P_BELOW_GT_60" in rule_ids(s) for s in h120)
    assert all(s.color == "red" for s in h120)  # > 60 % is red
    assert all(not rule_ids(s) & {"P_BELOW_GT_30", "P_BELOW_GT_60"} for s in h180)
    assert all(s.p_below_limits == 0.05 for s in res.statuses)  # now = nowcast, lead 0


def test_prediction_never_lowers_the_observation_color(monkeypatch: pytest.MonkeyPatch) -> None:
    """ADR 0007: max(model, observation rules). A low p cannot clear a bad METAR."""
    patch_model(monkeypatch, FakeModel(lambda lead: 0.0))
    src = FakeSource()
    src.metar_records = [metar(s, visib="1") for s in {i for g in SEGMENTS for i in g.stations}]
    res = run_cycle(src, FixedClock(NOW), SEGMENTS, data_dir=DATA)
    assert all(s.color == "red" for s in res.statuses)
    assert all(s.color == "red" for h in res.horizons for s in h.statuses)


def test_prediction_facts_exist_and_carry_the_message_numbers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_model(monkeypatch, FakeModel(lambda lead: 0.35 if lead < 90 else 0.72))
    res = cycle()
    facts = {f.id: f for f in res.facts}
    seen = 0
    for st in all_statuses(res):
        for h in st.hits:
            for fid in h.fact_ids:
                assert fid in facts, fid
            if h.rule_id in ("P_BELOW_GT_30", "P_BELOW_GT_60"):
                seen += 1
                fact = facts[h.fact_ids[0]]
                assert fact.kind == "prediction" and fact.source == "SkyCheck weather model v1"
                assert fact.values["probability_pct"] == round((st.p_below_limits or 0) * 100)
                numbers = {int(n) for n in re.findall(r"\d+", h.message)}
                allowed = {v for v in fact.values.values() if isinstance(v, int | float)}
                assert numbers <= allowed, (h.message, fact.values)
                assert fact.id == f"F-PRED-{st.segment_id}-{max(st.valid_at, NOW):%Y%m%d%H%M}"
    assert seen > 10


# ------------------------------------------------------------------ flights use the ETA lead
def test_flights_are_colored_from_the_prediction_at_each_eta(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = FakeModel(lambda lead: min(0.99, lead / 100))  # 40 min -> 0.40, 70 min -> 0.70
    patch_model(monkeypatch, model)
    res = cycle(FLIGHT_NOW)
    future = [d for d in res.flights if d.flight.departure_at > FLIGHT_NOW]
    assert future
    checked = 0
    for d in future:
        for st, t in zip(d.statuses_at_eta, d.flight.timings, strict=True):
            lead = (t.enter_at - FLIGHT_NOW).total_seconds() / 60
            if lead > 180:
                continue
            checked += 1
            assert st.p_below_limits == pytest.approx(min(0.99, lead / 100))
            assert any(abs(c - lead) < 1e-6 for c in model.calls), "model asked at ETA - now"
            if 30 < lead < 60:
                assert "P_BELOW_GT_30" in rule_ids(st) and "P_BELOW_GT_60" not in rule_ids(st)
            if lead > 60:
                assert "P_BELOW_GT_60" in rule_ids(st) and st.color == "red"
    assert checked > 10


def test_flight_in_40_minutes_not_just_the_current_metar(monkeypatch: pytest.MonkeyPatch) -> None:
    """The METARs are fine now (lead 0 -> p 0.05) but the model says 0.5 at the ETA."""
    patch_model(monkeypatch, FakeModel(lambda lead: 0.05 if lead < 1 else 0.5))
    res = cycle(FLIGHT_NOW)
    now_sts = {s.segment_id: s for s in res.statuses}
    assert all("P_BELOW_GT_30" not in rule_ids(s) for s in now_sts.values())
    soon = [
        d
        for d in res.flights
        if timedelta(0) < d.flight.departure_at - FLIGHT_NOW <= timedelta(minutes=180)
    ]
    assert soon
    for d in soon:
        first = d.statuses_at_eta[0]
        assert first.p_below_limits == 0.5 and "P_BELOW_GT_30" in rule_ids(first)
        assert first.color in ("yellow", "red")


# ------------------------------------------------------------------ determinism, real model
def test_real_model_replay_is_deterministic_and_probabilities() -> None:
    at = datetime(2026, 6, 18, 17, 30, tzinfo=UTC)

    def run() -> CycleResult:
        return run_cycle(
            ReplaySource(DEMO, data_dir=DATA), FixedClock(at), data_dir=DATA, replay_date="x"
        )

    a, b = run(), run()
    assert a.model_dump_json() == b.model_dump_json()
    ps = [s.p_below_limits for s in all_statuses(a)]
    assert all(p is None or 0.0 <= p <= 1.0 for p in ps)
    assert all(s.p_below_limits is not None for s in a.statuses)  # demo day has full history
    assert all(s.p_below_limits is not None for h in a.horizons for s in h.statuses)


def test_history_has_three_hours_of_metars_in_the_demo_pack_and_live_request() -> None:
    from skycheck.ingest import aviationweather

    assert aviationweather.request_for("metar")[1]["hours"] >= 4
    at = datetime(2026, 6, 18, 18, 0, tzinfo=UTC)
    res = ReplaySource(DEMO, data_dir=DATA).fetch("metar", at)
    hist = [o for o in history_from_metars(res) if o.station == "KMCO"]
    span = max(o.observed_at for o in hist) - min(o.observed_at for o in hist)
    assert span >= timedelta(hours=3)


# ------------------------------------------------------------------ GET /api/corridor?at=
def served(res: CycleResult, wall: datetime = API_NOW) -> TestClient:
    store = MemoryCycleStore()
    store.put(res)
    return api(store, FixedClock(wall))


def test_corridor_at_selects_the_horizon(monkeypatch: pytest.MonkeyPatch) -> None:
    patch_model(monkeypatch, FakeModel(lambda lead: round(lead) / 200))
    res = cycle(API_NOW)
    client = served(res)

    def statuses(q: str) -> list[SegmentStatus]:
        r = client.get(f"/api/corridor{q}")
        assert r.status_code == 200, r.text
        return CycleResult.model_validate(r.json()).statuses

    assert statuses("") == res.statuses == statuses("?at=0")
    assert statuses("?at=60") == res.horizons[0].statuses
    assert statuses("?at=120") == res.horizons[1].statuses
    iso = (API_NOW + timedelta(minutes=180)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert statuses(f"?at={iso}") == res.horizons[2].statuses
    assert statuses("?at=45") == res.horizons[0].statuses  # nearest
    assert statuses("?at=30") == res.horizons[0].statuses  # a tie goes to the later one
    assert statuses("?at=29") == res.statuses
    body = CycleResult.model_validate(client.get("/api/corridor?at=60").json())
    assert len(body.horizons) == 3 and body.flights  # shape unchanged


@pytest.mark.parametrize(
    "at",
    ["181", "-5", "abc", "2026-11-26T09:00:00", "2026-11-25T07:00:00Z", "2026-11-26T12:00:00Z"],
)
def test_corridor_at_invalid_is_422(at: str) -> None:
    client = served(cycle(API_NOW))
    assert client.get("/api/corridor", params={"at": at}).status_code == 422


def test_horizons_are_reaged_with_the_rest(monkeypatch: pytest.MonkeyPatch) -> None:
    patch_model(monkeypatch, FakeModel(lambda lead: 0.0))
    res = cycle(API_NOW)
    client = served(res, wall=API_NOW + timedelta(minutes=20))  # worker silent for 20 min
    for q in ("", "?at=60", "?at=180"):
        body = CycleResult.model_validate(client.get(f"/api/corridor{q}").json())
        assert body.statuses and all(s.color == "red" for s in body.statuses), q
        assert all(h.color == "red" for h in (s for hz in body.horizons for s in hz.statuses))
        assert all(d.flight.status == "red" for d in body.flights)


def test_a_station_that_ages_out_turns_the_horizon_red_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_model(monkeypatch, FakeModel(lambda lead: 0.0))
    res = cycle(API_NOW)
    # METARs are 0 min old at the cycle; 91 min of wall time later they are too old (limit 90),
    # while the worker (limit 15 min) is also stale: both paths must give red.
    late = reage_result(res, res.written_at + timedelta(minutes=91))
    assert all(s.color == "red" for h in late.horizons for s in h.statuses)


# ------------------------------------------------------------------ review fix: traffic ages
def test_traffic_older_than_max_age_is_red_everywhere(monkeypatch: pytest.MonkeyPatch) -> None:
    patch_model(monkeypatch, FakeModel(lambda lead: 0.0))
    res = cycle(API_NOW)
    assert {s.traffic_color for s in res.statuses} == {"green"}
    fresh = reage_result(res, res.written_at + timedelta(minutes=1))
    assert {s.traffic_color for s in fresh.statuses} == {"green"}
    gap = reage_result(res, res.written_at + timedelta(minutes=4))  # 120-360 s: coverage gap
    assert {s.traffic_color for s in gap.statuses} == {"yellow"}
    late = reage_result(res, res.written_at + timedelta(minutes=7))  # > 360 s
    sts = all_statuses(late)
    assert sts and all(s.traffic_color == "red" and s.color == "red" for s in sts)
    assert late.flights and all(d.flight.status == "red" for d in late.flights)
    facts = {f.id for f in late.facts}
    assert all(fid in facts for s in sts for h in s.hits for fid in h.fact_ids)
    hit = next(h for h in late.statuses[0].hits if h.rule_id == "NO_DATA")
    assert hit.fact_ids == [f"F-FRESH-TRAFFIC-AGED-{res.valid_at:%Y%m%d%H%M}"]
    assert hit.threshold_source == "TEAM DEMO SETTING"


def test_traffic_age_counts_the_age_at_the_cycle() -> None:
    """Traffic already 4 min old at the cycle is stale 2.5 min later (limit 6 min)."""
    src = FakeSource()
    src.fetched_at = NOW - timedelta(minutes=4)  # every feed's snapshot is 4 min old
    res = run_cycle(src, FixedClock(NOW), SEGMENTS, data_dir=DATA)
    # 4 min old: older than TRAFFIC_GAP_AGE (2 min) = yellow coverage gap, not yet red
    assert {s.traffic_color for s in res.statuses} == {"yellow"}
    late = reage_result(res, res.written_at + timedelta(minutes=3))
    assert {s.traffic_color for s in late.statuses} == {"red"}


# ------------------------------------------------------------------ review fixes: misc
def test_gairmet_convective_gives_no_hit() -> None:
    from tests.core.conftest import LINE, hazard, square

    lat = LINE[0][1]
    area = hazard(square(lat, LINE[0][0], 0.2), kind="convective", hid="G-1")
    gairmet = area.model_copy(update={"feed": "gairmet"})
    st = rules.evaluate_segment(inputs(hazards=[gairmet]))
    assert "TS_WITHIN_20" not in {h.rule_id for h in st.hits}
    cwa = rules.evaluate_segment(inputs(hazards=[area]))
    assert "TS_WITHIN_20" in {h.rule_id for h in cwa.hits}  # the same area as a CWA does


def test_pipeline_error_has_one_typed_marker() -> None:
    st = rules.evaluate_segment(inputs(p_below_limits=2.0))  # out of range -> pipeline error
    assert any(is_pipeline_error(h) for h in st.hits) and st.color == "red"
    assert not any(is_pipeline_error(h) for h in rules.evaluate_segment(inputs()).hits)


def test_eta_merge_keeps_every_station_and_prediction_hit_exactly_once() -> None:
    """With no hazards the ETA status has the base evaluation's hits and nothing else; the
    rule ids judged from observations/prediction are listed in one constant."""
    from tests.test_flights import INFO, ctx

    c = ctx()
    bad = {
        "KLAL": c.obs_by_icao["KLAL"].model_copy(update={"visibility_mi": 2.0, "ceiling_ft": 500}),
        "KTPA": c.obs_by_icao["KTPA"].model_copy(update={"present_weather": ["TS"]}),
    }
    c = dataclasses.replace(c, obs_by_icao=bad)
    st = status_at_eta(INFO, c.now + timedelta(minutes=30), c.now + timedelta(minutes=40), c)
    base = rules.evaluate_segment(
        inputs(valid_at=c.now, p_below_limits=None, obs_by_icao=bad, hazards=[])
    )
    assert sorted(h.rule_id for h in st.hits) == sorted(h.rule_id for h in base.hits)
    assert {h.rule_id for h in st.hits} - {"TS_WITHIN_20"} <= OBS_OR_PREDICTION_RULE_IDS


def test_flights_503_when_the_schedule_cannot_be_built(monkeypatch: pytest.MonkeyPatch) -> None:
    res = cycle(API_NOW)
    assert res.flights
    empty = res.model_copy(update={"flights": []})
    client = served(empty)
    assert client.get("/api/flights").status_code == 200  # schedule is fine: an empty list is real

    def broken(*a: Any, **k: Any) -> Any:
        raise OSError("corridor files gone")

    monkeypatch.setattr("skycheck.cycle.load_corridor", broken)
    r = client.get("/api/flights")
    assert r.status_code == 503 and "SIM schedule unavailable" in r.json()["detail"]
    assert client.get("/api/flights/SIM-101").status_code == 503


def test_cycle_with_unreadable_schedule_has_no_flights_but_horizons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(*a: Any, **k: Any) -> Any:
        raise OSError("gone")

    monkeypatch.setattr("skycheck.cycle.load_corridor", broken)
    res = cycle()
    assert res.flights == [] and len(res.horizons) == 3  # horizons do not depend on the schedule
