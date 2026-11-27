"""The M7 traffic eval: staged intruders, injection, scoring and the result shape.

Runs on a ~16-minute slice of the committed demo-day pack (2026-06-18), so it stays fast.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from evals import run as R
from evals import traffic as T
from evals import traffic_staged as S
from skycheck.core import thresholds as th
from skycheck.ingest.traffic import fixes_of

SPEC = T.DaySpec("2026-06-18", T.DEMO_ROOT, "adsb.lol demo-day pack")
START = datetime(2026, 6, 18, 18, 0, tzinfo=UTC)
T_EVENT = datetime(2026, 6, 18, 18, 15, 37, tzinfo=UTC)
END = datetime(2026, 6, 18, 18, 16, tzinfo=UTC)

pytestmark = pytest.mark.skipif(
    not (T.DEMO_ROOT / "2026-06-18" / "traffic").is_dir(), reason="demo-day pack missing"
)


@pytest.fixture(scope="module")
def ctx() -> T.DayCtx:
    return T.day_context(SPEC, START, END)


def _mid_segment_flight(ctx: T.DayCtx) -> Any:
    for p in ctx.planned:
        f = T._flight(p, T_EVENT)
        kin = S.taxi_velocity(f, ctx.lines, T_EVENT)
        if kin is None:
            continue
        _, d = T._nearest(kin[0], kin[1], {**ctx.entry_exit, **ctx.junctions})
        if d >= T.MID_SEGMENT_MI:
            return f
    pytest.skip("no SIM flight mid-segment at the test time")


@pytest.fixture(scope="module")
def head_on(ctx: T.DayCtx) -> S.StagedCall:
    f = _mid_segment_flight(ctx)
    rng = S.seeded_rng("test", "head_on")
    return S.build_call(
        "STG-test-1", "stg001", "head_on", f, T_EVENT, ctx.lines, rng, miss_mi=0.5, dv_ft=200.0
    )


@pytest.fixture(scope="module")
def day(head_on: S.StagedCall) -> dict[str, Any]:
    return T.run_day(SPEC, start=START, end=END, calls=[head_on])


def test_staged_geometry_passes_inside_the_zone(head_on: S.StagedCall) -> None:
    assert head_on.true_cpa_mi is not None and head_on.true_cpa_vertical_ft is not None
    assert head_on.true_cpa_mi <= 0.5 + 1e-6
    assert head_on.true_cpa_vertical_ft == pytest.approx(200.0)
    assert head_on.fixes[0].t <= T_EVENT - timedelta(minutes=12)
    gaps = {
        (b.t - a.t).total_seconds() for a, b in zip(head_on.fixes, head_on.fixes[1:], strict=False)
    }
    assert gaps == {S.FIX_S}


def test_build_call_is_deterministic(ctx: T.DayCtx, head_on: S.StagedCall) -> None:
    f = _mid_segment_flight(ctx)
    again = S.build_call(
        "STG-test-1",
        "stg001",
        "head_on",
        f,
        T_EVENT,
        ctx.lines,
        S.seeded_rng("test", "head_on"),
        miss_mi=0.5,
        dv_ft=200.0,
    )
    assert again.fixes == head_on.fixes


def test_injected_state_vector_parses_like_real_traffic(
    ctx: T.DayCtx, head_on: S.StagedCall
) -> None:
    src = T.StagedSource(ctx.src, [head_on])
    res = src.fetch("traffic", T_EVENT - timedelta(minutes=5))
    mine = [f for f in fixes_of(res) if f.icao24 == "stg001"]
    assert len(mine) == 1
    fix = mine[0]
    assert not fix.on_ground and fix.callsign == "STAGED1"
    want = head_on.fix_at(res.fetched_at)
    assert want is not None
    assert fix.point.alt_ft == pytest.approx(want.alt_ft, abs=0.1)
    hist = src.traffic_history(T_EVENT, th.TRAFFIC_HISTORY_S.value)
    assert all(any(r.ref.startswith("traffic:stg001:") for r in s.records) for s in hist.snapshots)


def test_staged_head_on_is_caught_with_warning(day: dict[str, Any]) -> None:
    (call,) = day["staged_calls"]
    assert call["staged"] is True and call["sim"] is True
    assert call["caught"] is True
    assert call["warning_min"] is not None and call["warning_min"] >= 5.0
    assert call["caught_by"] in ("both", "dead_reckoning_only", "learned_only")
    assert day["staged_caught"] == day["staged_total"] == 1
    assert day["cycles_traffic_ok"] == day["cycles"] == 17
    assert day["cycles_conflict_error"] == 0


def test_verify_alarm_uses_the_recorded_path(ctx: T.DayCtx, head_on: S.StagedCall) -> None:
    f = _mid_segment_flight(ctx)
    now = T_EVENT - timedelta(minutes=5)
    # the staged path itself (noise-free enough) truly passes within the zone
    close = [T.TruthFix(x.t, x.lat, x.lon, x.alt_ft) for x in head_on.fixes[::6]]
    assert T.verify_alarm(close, f, ctx.lines, now, T_EVENT, None) == "real"
    # the same path 0.2 deg north (~14 mi) never does
    far = [T.TruthFix(x.t, x.lat + 0.2, x.lon, x.alt_ft) for x in close]
    assert T.verify_alarm(far, f, ctx.lines, now, T_EVENT, None) == "false_alarm"
    # 3,000 ft above: laterally close, vertically clear
    high = [T.TruthFix(x.t, x.lat, x.lon, x.alt_ft + 3000) for x in close]
    assert T.verify_alarm(high, f, ctx.lines, now, T_EVENT, None) == "false_alarm"
    # the track ends before the predicted closest point: cannot be judged
    short = [x for x in far if x.t <= now + timedelta(minutes=1)]
    assert T.verify_alarm(short, f, ctx.lines, now, T_EVENT, None) == "unverifiable"
    # unknown altitude while laterally close
    unk = [T.TruthFix(x.t, x.lat, x.lon, None) for x in close]
    assert T.verify_alarm(unk, f, ctx.lines, now, T_EVENT, None) == "altitude_unknown"


def test_result_json_schema(day: dict[str, Any], tmp_path: Path) -> None:
    res = T.summarize([day], [SPEC], [])
    out = tmp_path / "traffic.json"
    out.write_text(json.dumps(res))
    d = json.loads(out.read_text())
    for key in (
        "eval",
        "date",
        "provider",
        "models",
        "test_period",
        "days",
        "set_size",
        "set_sizes",
        "targets",
        "metrics",
        "targets_met",
        "notes",
        "data_sha256",
    ):
        assert key in d, key
    assert d["eval"] == "traffic" and d["provider"] == "code"
    assert d["targets"]["staged_caught"] == 1.0
    m = d["metrics"]
    assert m["close_calls_total"] == 1 and m["close_calls_caught"] == 1
    assert m["staged_caught"] == 1.0 and d["targets_met"] is True
    for k in ("min_warning_min", "median_warning_min", "max_warning_min", "false_alarms_per_hour"):
        assert isinstance(m[k], int | float), k
    assert d["set_sizes"]["cycles"] == 17 and d["set_sizes"]["sim_airborne_hours"] > 0
    assert d["models"]["trajectory_artifact_sha256"]
    assert d["days"][0]["day"] == "2026-06-18"


def test_missed_call_is_reported_not_hidden(day: dict[str, Any]) -> None:
    missed = json.loads(json.dumps(day))
    missed["staged_calls"][0].update(caught=False, warning_min=None, caught_by=None)
    res = T.summarize([missed], [SPEC], [])
    assert res["metrics"]["close_calls_caught"] == 0
    assert res["metrics"]["staged_caught"] == 0.0
    assert res["targets_met"] is False


def test_registered_in_the_eval_runner() -> None:
    assert R.EVALS["traffic"] is T.run
