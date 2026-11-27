"""Traffic eval (M7): replayed days with SIM taxis and staged close calls.

``uv run python -m evals.run traffic`` (from services/api) -> ``evals/results/traffic.json``.

What runs is the cycle's own traffic code path, unchanged: every minute of each SIM day,
``cycle._traffic_layer`` reads the recorded snapshots through ``ReplaySource`` (``fetch`` +
``traffic_history``), builds tracks (``ingest/traffic.build_tracks``, with the learned
trajectory model), and calls ``core/conflict.check_conflicts`` with dead reckoning AND the
learned model (the more cautious one wins). The only thing the eval adds is staged intruders
(`evals/traffic_staged.py`), injected into the recorded snapshots as ordinary state vectors.

Scored (docs/build-plan.md M7; ADR 0009):
- staged close calls caught: an ``in_zone`` conflict for the (SIM flight, intruder) pair at a
  cycle strictly before the designed pass time ``t_event``. Warning = t_event - first such cycle.
- false alarms per SIM-airborne hour: new in_zone episodes per (flight, icao24) on REAL aircraft
  (a new episode = the pair was not in_zone at the previous evaluated minute, as alerts.py
  counts them between cycles) whose RECORDED path over the next 11 min never came within
  ALERT_LATERAL and ALERT_VERTICAL of the taxi's scheduled path. Unverifiable episodes (track
  ends before the predicted CPA, or altitude unknown) are counted separately and added to the
  upper-bound rate.
- "near" advisories per SIM-airborne hour (new near-only episodes on real aircraft).

Thresholds are the product's (core/thresholds.py); nothing here is tuned on this eval.
Deterministic: same recordings + same code = the same JSON (seeds are SHA-256 of the day).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import statistics
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from evals.paths import RESULTS_DIR
from evals.traffic_staged import (
    JUNCTIONS,
    KINDS,
    LEAD_MIN,
    Kind,
    StagedCall,
    build_call,
    seeded_rng,
    taxi_velocity,
)
from skycheck import cycle
from skycheck.clock import SystemClock
from skycheck.config import REPO_ROOT
from skycheck.contracts import FeedName, Flight
from skycheck.core import conflict, geo
from skycheck.core import thresholds as th
from skycheck.ingest.source import FeedResult, RawRecord, TrafficHistory
from skycheck.ingest.sources import ReplaySource
from skycheck.ingest.traffic import fixes_of
from skycheck.ml.trajectory_model import DEFAULT_ARTIFACT
from skycheck.sim.schedule import DAY_START_HOUR_Z, PlannedFlight, build_schedule, load_corridor

LOG = logging.getLogger(__name__)

RESULT_PATH = RESULTS_DIR / "traffic.json"
DATA_DIR = REPO_ROOT / "data"
DEMO_ROOT = DATA_DIR / "fixtures" / "demo-day" / "recordings"
LOCAL_ROOT_ENV = "SKYCHECK_LOCAL_RECORDINGS"  # the local recorder's root (git-ignored)
LOCAL_ROOT_DEFAULT = DATA_DIR / "recordings"
# Local recordings are still being written; the eval freezes them here so reruns agree.
LOCAL_UNTIL = datetime(2026, 11, 27, 21, 0, tzinfo=UTC)
SIM_DAY_HOURS = 14  # 12Z -> 02Z next day (sim/schedule.py)
STEP = timedelta(minutes=1)
COVERAGE_BEFORE_MIN = 13  # a staged call needs ok traffic at every minute of t_event - 13 .. t
CALL_SPACING_MIN = 20  # per flight
CALL_SPACING_ANY_MIN = 4
MIN_CALLS_PER_DAY = 5
FILL_SPACING_MIN = 5.0  # per flight, only when filling a thin day
ENTRY_EXIT_PLACE_MI = 1.5
JUNCTION_PLACE_MI = 1.0
MID_SEGMENT_MI = 3.0
TRUTH_WINDOW_MIN = 11.0
TRUTH_STEP_S = 5.0
TRUTH_MAX_GAP_S = 300.0
MIN_OK_CYCLES = 30  # a recorded day with less ok traffic than this is not evaluated
EVAL_SEED = "v1"


@dataclass(frozen=True)
class DaySpec:
    day: str  # SIM day (ISO date); the window is day 12Z -> next day 02Z
    root: Path
    source: str  # "adsb.lol demo-day pack" | "OpenSky local recorder"
    until: datetime | None = None


def local_root() -> Path:
    return Path(os.environ.get(LOCAL_ROOT_ENV) or LOCAL_ROOT_DEFAULT)


def available_days() -> list[DaySpec]:
    """Every SIM day with recorded traffic: the committed demo pack, then local recorder days."""
    out: list[DaySpec] = []
    if (DEMO_ROOT / "2026-06-18" / "traffic").is_dir():
        out.append(DaySpec("2026-06-18", DEMO_ROOT, "adsb.lol demo-day pack"))
    root = local_root()
    if root.is_dir():
        days = sorted(
            p.name
            for p in root.iterdir()
            if p.is_dir() and (p / "traffic").is_dir() and len(p.name) == 10
        )
        for d in days:
            if date.fromisoformat(d) <= LOCAL_UNTIL.date():
                out.append(DaySpec(d, root, "OpenSky local recorder", LOCAL_UNTIL))
    return out


# ------------------------------------------------------------------ injection
class StagedSource:
    """ReplaySource plus staged intruders: each recorded snapshot also carries, for every
    staged intruder, its newest fix at the snapshot time (one state per aircraft, like a feed).
    """

    def __init__(self, base: ReplaySource, calls: Sequence[StagedCall]) -> None:
        self.base = base
        self.calls = list(calls)

    def inject(self, res: FeedResult) -> FeedResult:
        if not res.ok or res.feed != "traffic" or not self.calls:
            return res
        snap = res.fetched_at
        extra: list[RawRecord] = []
        for c in self.calls:
            fix = c.fix_at(snap)
            if fix is None:
                continue
            ref = f"traffic:{c.icao24}:{int(snap.timestamp())}"
            extra.append(RawRecord("traffic", ref, fix.t, c.state_vector(fix)))
        return replace(res, records=[*res.records, *extra]) if extra else res

    def fetch(self, feed: FeedName, at: datetime) -> FeedResult:
        return self.inject(self.base.fetch(feed, at))

    def traffic_history(self, at: datetime, span_s: float) -> TrafficHistory:
        h = self.base.traffic_history(at, span_s)
        return TrafficHistory([self.inject(s) for s in h.snapshots], h.origin_url)

    def disable(self, name: str) -> None:  # Source protocol; unused here
        self.base.disable(name)

    def enable(self, name: str) -> None:
        self.base.enable(name)


# ------------------------------------------------------------------ per-cycle record
@dataclass
class PairState:
    severity: str  # "near" | "in_zone"
    dr_in_zone: bool
    learned_in_zone: bool
    t_cpa: datetime
    lateral_mi: float
    vertical_ft: float | None


@dataclass
class CycleRec:
    now: datetime
    ok: bool
    error: str | None = None
    airborne: int = 0
    pairs: dict[tuple[str, str], PairState] = field(default_factory=dict)


def _pairs(conflicts: Iterable[conflict.Conflict]) -> dict[tuple[str, str], PairState]:
    """Per (flight, aircraft) over all its segments: worst severity, which predictors were
    in_zone. alerts.py keys episodes the same way (flight_id, icao24)."""
    out: dict[tuple[str, str], PairState] = {}
    for c in conflicts:
        key = (c.flight_id, c.icao24)
        inz = c.severity == "in_zone"
        dr = inz and c.predictor in ("dead_reckoning", "both")
        ml = inz and c.predictor in ("learned", "both")
        cur = out.get(key)
        if cur is None:
            out[key] = PairState(c.severity, dr, ml, c.t_cpa, c.lateral_mi, c.vertical_ft)
            continue
        if inz and cur.severity != "in_zone":
            cur.severity, cur.t_cpa, cur.lateral_mi, cur.vertical_ft = (
                "in_zone",
                c.t_cpa,
                c.lateral_mi,
                c.vertical_ft,
            )
        cur.dr_in_zone |= dr
        cur.learned_in_zone |= ml
    return out


# ------------------------------------------------------------------ day context
@dataclass
class DayCtx:
    spec: DaySpec
    src: ReplaySource
    start: datetime
    end: datetime
    planned: list[PlannedFlight]
    lines: dict[str, list[tuple[float, float]]]
    entry_exit: dict[str, tuple[float, float]]
    junctions: dict[str, tuple[float, float]]
    ok_at: dict[datetime, FeedResult]  # minute -> the traffic fetch at that minute (ok or not)


def _waypoints() -> dict[str, tuple[float, float]]:
    doc = json.loads((DATA_DIR / "corridor" / "waypoints.json").read_text())
    return {w["ident"]: (float(w["lat"]), float(w["lon"])) for w in doc["waypoints"]}


def day_context(
    spec: DaySpec, start: datetime | None = None, end: datetime | None = None
) -> DayCtx:
    d0 = datetime.fromisoformat(spec.day).replace(tzinfo=UTC) + timedelta(hours=DAY_START_HOUR_Z)
    s = start or d0
    e = end or d0 + timedelta(hours=SIM_DAY_HOURS)
    if spec.until is not None:
        e = min(e, spec.until)
    src = ReplaySource(spec.root, data_dir=DATA_DIR)
    ok_at: dict[datetime, FeedResult] = {}
    t = s
    while t <= e:
        ok_at[t] = src.fetch("traffic", t)
        t += STEP
    wps = _waypoints()
    return DayCtx(
        spec=spec,
        src=src,
        start=s,
        end=e,
        planned=build_schedule(spec.day, load_corridor(DATA_DIR)),
        lines=cycle.load_segment_lines(DATA_DIR),
        entry_exit=cycle.load_entry_exit(DATA_DIR),
        junctions={j: wps[j] for j in JUNCTIONS},
        ok_at=ok_at,
    )


def _flight(p: PlannedFlight, now: datetime) -> Flight:
    return cycle._provisional_flight(p, now)  # noqa: SLF001 - the cycle's own Flight builder


def _covered(ctx: DayCtx, t_event: datetime) -> bool:
    """Ok traffic at every evaluated minute from t_event - COVERAGE_BEFORE_MIN to t_event."""
    lo = t_event - timedelta(minutes=COVERAGE_BEFORE_MIN)
    mins = [m for m in ctx.ok_at if lo <= m < t_event]
    return len(mins) >= COVERAGE_BEFORE_MIN and all(ctx.ok_at[m].ok for m in mins)


def _nearest(lat: float, lon: float, pts: Mapping[str, tuple[float, float]]) -> tuple[str, float]:
    return min(
        ((k, geo.haversine_mi(lat, lon, v[0], v[1])) for k, v in sorted(pts.items())),
        key=lambda kv: kv[1],
    )


def choose_calls(ctx: DayCtx, kinds: Sequence[Kind] = KINDS) -> tuple[list[StagedCall], list[str]]:
    """One staged call per geometry kind, at a seeded (flight, time) that fits it."""
    rng = seeded_rng(EVAL_SEED, ctx.spec.day)
    notes: list[str] = []
    grid: list[tuple[PlannedFlight, datetime, str | None, str]] = []  # flight, t, near, place
    for p in ctx.planned:
        t = max(ctx.start + timedelta(minutes=COVERAGE_BEFORE_MIN), p.departure_at)
        t = t.replace(second=37, microsecond=0)
        last = p.timings[-1].exit_at if p.timings else p.departure_at
        while t <= min(last, ctx.end - timedelta(minutes=1)):
            if _covered(ctx, t):
                f = _flight(p, t)
                kin = taxi_velocity(f, ctx.lines, t)
                if kin is not None:
                    ee, d_ee = _nearest(kin[0], kin[1], ctx.entry_exit)
                    jn, d_jn = _nearest(kin[0], kin[1], ctx.junctions)
                    if d_ee <= ENTRY_EXIT_PLACE_MI:
                        grid.append((p, t, ee, "entry_exit"))
                    elif d_jn <= JUNCTION_PLACE_MI:
                        grid.append((p, t, jn, "junction"))
                    elif min(d_ee, d_jn) >= MID_SEGMENT_MI:
                        grid.append((p, t, None, "mid"))
            t += timedelta(minutes=1)
    calls: list[StagedCall] = []

    def pick(kind: Kind, per_flight_min: float) -> bool:
        place = kind if kind in ("entry_exit", "junction") else "mid"
        cands = [
            g
            for g in grid
            if g[3] == place
            and all(
                abs((g[1] - c.t_event).total_seconds()) >= 60 * CALL_SPACING_ANY_MIN
                and (
                    g[0].id != c.flight_id
                    or abs((g[1] - c.t_event).total_seconds()) >= 60 * per_flight_min
                )
                for c in calls
            )
        ]
        if not cands:
            return False
        p, t, near, _ = rng.choice(cands)
        n = len(calls) + 1
        calls.append(
            build_call(
                f"STG-{ctx.spec.day}-{n}",
                f"stg{n:03d}",
                kind,
                _flight(p, t),
                t,
                ctx.lines,
                rng,
                near=near,
            )
        )
        return True

    for kind in kinds:
        if not pick(kind, CALL_SPACING_MIN):
            notes.append(f"{ctx.spec.day}: no SIM flight time fits a staged '{kind}' call")
    # A thinly recorded day: fill up to MIN_CALLS_PER_DAY with more intruders on the flights
    # that are covered (each intruder is its own pair, so they do not interact).
    filled = 0
    progress = True
    while len(calls) < MIN_CALLS_PER_DAY and progress:
        progress = False
        for kind in kinds:
            if len(calls) >= MIN_CALLS_PER_DAY:
                break
            if pick(kind, FILL_SPACING_MIN):
                filled += 1
                progress = True
    if filled:
        notes.append(
            f"{ctx.spec.day}: only {len(calls) - filled} geometry kinds fit the recorded "
            f"coverage; {filled} more staged calls added on the same flights "
            f"(>= {FILL_SPACING_MIN:g} min apart per flight)"
        )
    if len(calls) < MIN_CALLS_PER_DAY:
        notes.append(f"{ctx.spec.day}: only {len(calls)} staged calls fit the recorded coverage")
    return calls, notes


# ------------------------------------------------------------------ the replay loop
def replay(ctx: DayCtx, calls: Sequence[StagedCall]) -> list[CycleRec]:
    staged = StagedSource(ctx.src, calls)
    recs: list[CycleRec] = []
    for now, res in sorted(ctx.ok_at.items()):
        if not res.ok:
            recs.append(CycleRec(now, False, res.error))
            continue
        layer = cycle._traffic_layer(  # noqa: SLF001 - the cycle's own traffic path
            staged, staged.inject(res), None, now, "replay", DATA_DIR
        )
        airborne = sum(1 for t in layer.tracks if t.sim)
        recs.append(CycleRec(now, True, layer.conflict_error, airborne, _pairs(layer.conflicts)))
    return recs


# ------------------------------------------------------------------ scoring
def _median(xs: Sequence[float]) -> float | None:
    return statistics.median(xs) if xs else None


def score_calls(calls: Sequence[StagedCall], recs: Sequence[CycleRec]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for c in calls:
        key = (c.flight_id, c.icao24)
        lo = c.t_event - timedelta(minutes=LEAD_MIN)
        before = [r for r in recs if r.ok and lo <= r.now < c.t_event]
        hits = [r for r in before if key in r.pairs and r.pairs[key].severity == "in_zone"]
        near = [r for r in before if key in r.pairs and r.pairs[key].severity == "near"]
        dr = [r for r in hits if r.pairs[key].dr_in_zone]
        ml = [r for r in hits if r.pairs[key].learned_in_zone]

        def warn(rs: Sequence[CycleRec], t_event: datetime = c.t_event) -> float | None:
            return None if not rs else (t_event - rs[0].now).total_seconds() / 60.0

        by = (
            "both" if dr and ml else "dead_reckoning_only" if dr else "learned_only" if ml else None
        )
        out.append(
            {
                "id": c.id,
                "staged": True,
                "sim": True,
                "icao24": c.icao24,
                "kind": c.kind,
                "flight_id": c.flight_id,
                "near": c.near,
                "t_event": c.t_event.isoformat(),
                "designed_miss_mi": round(c.miss_mi, 3),
                "designed_vertical_ft": round(c.dv_ft, 1),
                "taxi_alt_ft": c.taxi_alt_ft,
                "true_cpa_mi": None if c.true_cpa_mi is None else round(c.true_cpa_mi, 3),
                "true_cpa_vertical_ft": None
                if c.true_cpa_vertical_ft is None
                else round(c.true_cpa_vertical_ft, 1),
                "caught": bool(hits),
                "warning_min": warn(hits),
                "warning_min_dead_reckoning": warn(dr),
                "warning_min_learned": warn(ml),
                "caught_by": by,
                "in_zone_cycles_before_event": len(hits),
                # the check looks 2-10 min ahead, so an episode ends before the pass itself
                "last_in_zone_min_before_event": None
                if not hits
                else round((c.t_event - hits[-1].now).total_seconds() / 60.0, 2),
                "in_zone_at_last_cycle_before_event": bool(
                    before
                    and key in before[-1].pairs
                    and before[-1].pairs[key].severity == "in_zone"
                ),
                "near_cycles_before_event": len(near),
                "cycles_before_event": len(before),
            }
        )
    return out


@dataclass(frozen=True)
class TruthFix:
    t: datetime
    lat: float
    lon: float
    alt_ft: float | None


def recorded_fixes(ctx: DayCtx) -> dict[str, list[TruthFix]]:
    """Every recorded fix of the day window (+ the truth window), per aircraft."""
    end = ctx.end + timedelta(minutes=TRUTH_WINDOW_MIN)
    if ctx.spec.until is not None:
        end = min(end, ctx.spec.until)
    span = (end - ctx.start).total_seconds() + th.TRAFFIC_HISTORY_S.value
    hist = ctx.src.traffic_history(end, span)
    by: dict[str, dict[datetime, TruthFix]] = {}
    for snap in hist.snapshots:
        for f in fixes_of(snap):
            alt = f.point.alt_ft
            if f.on_ground and alt is None:
                alt = 0.0  # on the ground: far below any taxi cruise altitude
            by.setdefault(f.icao24, {})[f.point.t] = TruthFix(
                f.point.t, f.point.lat, f.point.lon, alt
            )
    return {k: sorted(v.values(), key=lambda x: x.t) for k, v in by.items()}


def verify_alarm(
    fixes: Sequence[TruthFix],
    flight: Flight,
    lines: Mapping[str, Sequence[tuple[float, float]]],
    now: datetime,
    t_cpa_pred: datetime,
    until: datetime | None,
) -> str:
    """'real' | 'false_alarm' | 'unverifiable' | 'altitude_unknown' from the RECORDED path."""
    hi = now + timedelta(minutes=TRUTH_WINDOW_MIN)
    if until is not None:
        hi = min(hi, until)
    before = [f for f in fixes if f.t <= now]
    pts = ([before[-1]] if before else []) + [f for f in fixes if now < f.t <= hi]
    covered_to = now
    unknown = False
    for a, b in zip(pts, pts[1:], strict=False):
        gap = (b.t - a.t).total_seconds()
        if gap > TRUTH_MAX_GAP_S or gap <= 0:
            continue
        n = max(1, int(gap // TRUTH_STEP_S))
        for k in range(n + 1):
            s = k / n
            t = a.t + (b.t - a.t) * s
            if t < now:
                continue
            covered_to = max(covered_to, t)
            p = conflict.sim_position(flight, lines, t)
            if p is None:
                continue
            lat, lon = a.lat + s * (b.lat - a.lat), a.lon + s * (b.lon - a.lon)
            if geo.haversine_mi(lat, lon, p[0], p[1]) > th.ALERT_LATERAL.value:
                continue
            if a.alt_ft is None or b.alt_ft is None or p[2] is None:
                unknown = True
                continue
            alt = a.alt_ft + s * (b.alt_ft - a.alt_ft)
            if abs(alt - p[2]) <= th.ALERT_VERTICAL.value:
                return "real"
    if unknown:
        return "altitude_unknown"
    taxi_done = flight.timings[-1].exit_at if flight.timings else now
    if covered_to >= min(t_cpa_pred, taxi_done, hi):
        return "false_alarm"
    return "unverifiable"


def score_alarms(ctx: DayCtx, recs: Sequence[CycleRec], staged_icao: set[str]) -> dict[str, Any]:
    fixes = recorded_fixes(ctx)
    planned = {p.id: p for p in ctx.planned}
    outcomes: dict[str, int] = {"real": 0, "false_alarm": 0, "unverifiable": 0}
    outcomes["altitude_unknown"] = 0
    near_eps = 0
    by_pred = {"dead_reckoning": 0, "learned": 0}
    examples: list[dict[str, Any]] = []
    prev: dict[tuple[str, str], PairState] = {}
    for r in recs:
        cur = r.pairs if r.ok else {}
        for key, st in sorted(cur.items()):
            if key[1] in staged_icao:
                continue
            was = prev.get(key)
            if st.severity == "near" and was is None:
                near_eps += 1
            if st.severity != "in_zone" or (was is not None and was.severity == "in_zone"):
                continue
            outcome = verify_alarm(
                fixes.get(key[1], []),
                _flight(planned[key[0]], r.now),
                ctx.lines,
                r.now,
                st.t_cpa,
                ctx.spec.until,
            )
            outcomes[outcome] += 1
            if outcome == "false_alarm":
                by_pred["dead_reckoning"] += int(st.dr_in_zone)
                by_pred["learned"] += int(st.learned_in_zone)
            if len(examples) < 10 and outcome != "false_alarm":
                examples.append(
                    {
                        "at": r.now.isoformat(),
                        "flight_id": key[0],
                        "icao24": key[1],
                        "outcome": outcome,
                    }
                )
        prev = cur
    return {
        "in_zone_episodes": sum(outcomes.values()),
        "outcomes": outcomes,
        "false_alarm_episodes_reaching_in_zone_by": by_pred,
        "near_episodes": near_eps,
        "non_false_alarm_examples": examples,
    }


def run_day(
    spec: DaySpec,
    *,
    start: datetime | None = None,
    end: datetime | None = None,
    calls: Sequence[StagedCall] | None = None,
) -> dict[str, Any]:
    t0 = time.monotonic()
    ctx = day_context(spec, start, end)
    notes: list[str] = []
    if calls is None:
        chosen, notes = choose_calls(ctx)
    else:
        chosen = list(calls)
    recs = replay(ctx, chosen)
    staged = score_calls(chosen, recs)
    alarms = score_alarms(ctx, recs, {c.icao24 for c in chosen})
    ok = [r for r in recs if r.ok]
    hours = sum(r.airborne for r in ok) / 60.0
    fa = alarms["outcomes"]["false_alarm"]
    upper = fa + alarms["outcomes"]["unverifiable"] + alarms["outcomes"]["altitude_unknown"]
    warns = [s["warning_min"] for s in staged if s["warning_min"] is not None]
    return {
        "day": spec.day,
        "traffic_source": spec.source,
        "window": {"start": ctx.start.isoformat(), "end": ctx.end.isoformat()},
        "cycles": len(recs),
        "cycles_traffic_ok": len(ok),
        "cycles_traffic_down": len(recs) - len(ok),
        "cycles_conflict_error": sum(1 for r in ok if r.error),
        "sim_airborne_hours": round(hours, 3),
        "staged_total": len(staged),
        "staged_caught": sum(1 for s in staged if s["caught"]),
        "warning_min": _stats(warns),
        "staged_calls": staged,
        "real_traffic_alerts": alarms,
        "false_alarms_per_hour": _rate(fa, hours),
        "false_alarms_per_hour_upper": _rate(upper, hours),
        "near_advisories_per_hour": _rate(alarms["near_episodes"], hours),
        "notes": notes,
        "runtime_s": round(time.monotonic() - t0, 1),
    }


def _rate(n: int, hours: float) -> float | None:
    return None if hours <= 0 else round(n / hours, 3)


def _stats(xs: Sequence[float]) -> dict[str, float | None]:
    return {
        "min": min(xs) if xs else None,
        "median": _median(xs),
        "max": max(xs) if xs else None,
    }


def _sha256(path: Path) -> str | None:
    if not path.is_file():
        return None
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _traffic_files_sha(days: Sequence[DaySpec]) -> str:
    h = hashlib.sha256()
    for spec in days:
        d = date.fromisoformat(spec.day)
        for folder in (d, d + timedelta(days=1)):
            p = spec.root / folder.isoformat() / "traffic"
            if not p.is_dir():
                continue
            for f in sorted(p.iterdir()):
                stamp = datetime.strptime(
                    f"{folder.isoformat()} {f.name[:7]}+0000", "%Y-%m-%d %H%M%SZ%z"
                )
                if spec.until is not None and stamp > spec.until:
                    continue
                h.update(f"{folder}/{f.name}".encode())
                h.update(f.read_bytes())
    return h.hexdigest()


def _model_info() -> dict[str, Any]:
    meta_path = DEFAULT_ARTIFACT.with_suffix(".meta.json")
    meta: dict[str, Any] = json.loads(meta_path.read_text()) if meta_path.is_file() else {}
    return {
        "trajectory": meta.get("model"),
        "trajectory_artifact_sha256": _sha256(DEFAULT_ARTIFACT.with_suffix(".npz")),
        "trajectory_data_sha256": meta.get("data_sha256"),
        "trajectory_local_recordings_until": meta.get("local_recordings_until"),
        "dead_reckoning": "core/conflict.py straight line",
    }


def run(
    limit: int | None = None,
    out: Path | None = RESULT_PATH,
    days: Sequence[DaySpec] | None = None,
) -> dict[str, Any]:
    t0 = time.monotonic()
    specs = list(days) if days is not None else available_days()
    if limit is not None:
        specs = specs[:limit]
    per_day: list[dict[str, Any]] = []
    skipped: list[str] = []
    for spec in specs:
        res = run_day(spec)
        if res["cycles_traffic_ok"] < MIN_OK_CYCLES:
            skipped.append(f"{spec.day} ({res['cycles_traffic_ok']} minutes of usable traffic)")
            continue
        per_day.append(res)
    result = summarize(per_day, specs, skipped)
    result["runtime_s"] = round(time.monotonic() - t0, 1)
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, indent=2) + "\n")
    return result


def summarize(
    per_day: Sequence[dict[str, Any]], specs: Sequence[DaySpec], skipped: Sequence[str]
) -> dict[str, Any]:
    calls = [c for d in per_day for c in d["staged_calls"]]
    caught = [c for c in calls if c["caught"]]
    warns = [c["warning_min"] for c in caught]
    hours = sum(d["sim_airborne_hours"] for d in per_day)
    outc = {"real": 0, "false_alarm": 0, "unverifiable": 0, "altitude_unknown": 0}
    near = 0
    for d in per_day:
        for k, v in d["real_traffic_alerts"]["outcomes"].items():
            outc[k] += v
        near += d["real_traffic_alerts"]["near_episodes"]
    upper = outc["false_alarm"] + outc["unverifiable"] + outc["altitude_unknown"]
    total = len(calls)
    frac = None if total == 0 else len(caught) / total
    metrics: dict[str, Any] = {
        "close_calls_caught": len(caught),
        "close_calls_total": total,
        "pct_close_calls_caught": None if frac is None else round(100.0 * frac, 1),
        "staged_caught": None if frac is None else round(frac, 4),
        "min_warning_min": min(warns) if warns else None,
        "median_warning_min": _median(warns),
        "max_warning_min": max(warns) if warns else None,
        "median_alert_ends_min_before_pass": _median(
            [c["last_in_zone_min_before_event"] for c in caught]
        ),
        "caught_by_both": sum(1 for c in caught if c["caught_by"] == "both"),
        "caught_by_dead_reckoning_only": sum(
            1 for c in caught if c["caught_by"] == "dead_reckoning_only"
        ),
        "caught_by_learned_only": sum(1 for c in caught if c["caught_by"] == "learned_only"),
        "false_alarms_per_hour": _rate(outc["false_alarm"], hours),
        "false_alarms_per_hour_upper": _rate(upper, hours),
        "near_advisories_per_hour": _rate(near, hours),
        "real_aircraft_in_zone_episodes": sum(outc.values()),
        "real_aircraft_confirmed_close": outc["real"],
        "false_alarm_episodes": outc["false_alarm"],
        "unverifiable_episodes": outc["unverifiable"] + outc["altitude_unknown"],
    }
    met = frac is not None and frac >= 1.0
    stamp = SystemClock().now()  # report stamp only; nothing scored depends on it
    names = ", ".join(d["day"] for d in per_day)
    return {
        "eval": "traffic",
        "date": stamp.date().isoformat(),
        "generated_at": stamp.isoformat(),
        "provider": "code",
        "model": _model_info()["trajectory"],
        "models": _model_info(),
        "test_period": f"replayed SIM days {names}" if names else "no recorded traffic days",
        "days": [
            {
                "day": d["day"],
                "traffic_source": d["traffic_source"],
                "window": d["window"],
                "cycles_traffic_ok": d["cycles_traffic_ok"],
                "sim_airborne_hours": d["sim_airborne_hours"],
                "staged": f"{d['staged_caught']}/{d['staged_total']}",
            }
            for d in per_day
        ],
        "days_skipped": list(skipped),
        "set_size": total,
        "set_sizes": {
            "days": len(per_day),
            "cycles": sum(d["cycles"] for d in per_day),
            "cycles_traffic_ok": sum(d["cycles_traffic_ok"] for d in per_day),
            "cycles_traffic_down": sum(d["cycles_traffic_down"] for d in per_day),
            "staged_calls": total,
            "sim_airborne_hours": round(hours, 3),
        },
        "data_sha256": _traffic_files_sha([s for s in specs if s.day in names]),
        "settings": {
            "alert_lateral_mi": th.ALERT_LATERAL.value,
            "alert_vertical_ft": th.ALERT_VERTICAL.value,
            "entry_exit_zone_factor": th.ENTRY_EXIT_ZONE_FACTOR.value,
            "lookahead_min": [th.TRAFFIC_LOOKAHEAD_MIN.value, th.TRAFFIC_LOOKAHEAD_MAX.value],
            "threshold_source": th.ALERT_LATERAL.source,
            "cycle_step_min": STEP.total_seconds() / 60.0,
            "seed": EVAL_SEED,
        },
        "targets": {"staged_caught": 1.0, "pct_close_calls_caught": 100.0},
        "metrics": metrics,
        "targets_met": met,
        "per_day": list(per_day),
        "notes": NOTES,
        "source": "cd services/api && uv run python -m evals.run traffic",
    }


NOTES: list[str] = [
    "Staged close calls are SYNTHETIC intruders (labeled staged, sim) injected into real "
    "recorded traffic; they fly ideal straight lines with small seeded noise, so they are "
    "easier to predict than real aircraft.",
    "The cycle is evaluated every 1 min (production runs every 5 min); a new alert episode is "
    "counted when a (flight, aircraft) pair is in zone and was not at the previous minute.",
    "False alarms are judged against the RECORDED future path of the real aircraft vs the SIM "
    "taxi's scheduled path (alert zone 1 mi / 500 ft, team demo setting). ADS-B / OpenSky "
    "altitudes are barometric and coarse; an aircraft that lands or leaves coverage before "
    "the predicted closest point is 'unverifiable' and only in the upper-bound rate.",
    "SIM taxis cruise at a constant 1,000-3,000 ft with no climb/descent, so real airliners "
    "on approach to TPA/MCO cross their altitude band often: false alarms cluster there.",
    "OpenSky local-recorder days have ~3.6 min between snapshots (anonymous access), so "
    "tracks have 1-2 fixes in the 6-min window: the learned model (needs >= 3 fixes) "
    "rarely runs there and dead reckoning carries the check. Local days are frozen at "
    "2026-11-27T21:00Z.",
    "The conflict check looks 2-10 min ahead (TRAFFIC_LOOKAHEAD_MIN = 2, spec), so a caught "
    "close call's in-zone alert stops about 2 min BEFORE the closest pass "
    "(median_alert_ends_min_before_pass); nothing in the check covers the last 2 minutes.",
    "A climbing intruder that levels off >1,000 ft below the taxi until ~2-4 min before the "
    "pass is the hardest geometry: dead reckoning sees it only once the climb shows in two "
    "fixes, and with the 2-min floor that leaves little or no warning.",
    "The trajectory model was fitted on 2026-06-18 12:00-17:00Z and on local recordings up "
    "to 2026-11-27T06:00Z, so those parts of the replay are in-sample for the learned model "
    "(dead reckoning has no fitted parameters).",
]


if __name__ == "__main__":  # pragma: no cover
    import sys

    r = run()
    print(json.dumps(r["metrics"], indent=2))
    sys.exit(0 if r["targets_met"] else 1)
